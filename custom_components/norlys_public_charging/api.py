"""Client for the documented Monta Public API (https://docs.public-api.monta.com).

Only documented endpoints are used:

* ``POST /auth/token``   (clientId + clientSecret)
* ``POST /auth/refresh`` (refreshToken; returns a *new* access + refresh token)
* ``GET  /auth/me``      (application info incl. userId and scopes)
* ``GET  /charges``      (scope ``charge-transactions``; page from 0, perPage
  1-100, fromDate/toDate filter on ``createdAt``)
* ``GET  /charges/{chargeId}`` (scope ``charge-transactions``)

The client has no Home Assistant dependencies; it receives an aiohttp session
(Home Assistant's shared session in production).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
import functools
import json
import logging
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import (
    API_BASE_URL,
    API_CHARGES_PATH,
    API_MAX_PER_PAGE,
    API_REFRESH_PATH,
    API_REQUEST_TIMEOUT,
    API_TOKEN_PATH,
    DEFAULT_RETRY_AFTER_SECONDS,
    MAX_RETRY_AFTER_SECONDS,
    TOKEN_EXPIRY_MARGIN,
)
from .models import parse_datetime
from .ratelimit import RateLimiter

_LOGGER = logging.getLogger(__name__)

API_ME_PATH = "/auth/me"
REQUIRED_SCOPE = "charge-transactions"
SCOPE_ALL = "all"

_json_loads = functools.partial(json.loads, parse_float=Decimal)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MontaError(Exception):
    """Base class for Monta API errors."""


class MontaConnectionError(MontaError):
    """Network problem or timeout. Transient: never triggers re-authentication."""


class MontaRateLimitError(MontaError):
    """HTTP 429. Transient."""

    def __init__(self, retry_after: float) -> None:
        """Initialize with the number of seconds to wait."""
        super().__init__(f"Rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class MontaApiError(MontaError):
    """Unexpected API response."""

    def __init__(
        self, status: int | None, error_code: str | None = None, message: str | None = None
    ) -> None:
        """Initialize."""
        super().__init__(f"HTTP {status} {error_code or ''} {message or ''}".strip())
        self.status = status
        self.error_code = error_code
        self.message = message


class MontaServerError(MontaApiError):
    """HTTP 5xx or an unexpected (non-JSON) error page. Transient."""


class MontaResponseError(MontaApiError):
    """The response did not have the documented shape. Transient."""


class MontaBadRequestError(MontaApiError):
    """HTTP 400."""


class MontaNotFoundError(MontaApiError):
    """HTTP 404 (RESOURCE_NOT_FOUND)."""


class MontaAuthError(MontaError):
    """Credentials are invalid or no longer accepted. Requires re-authentication."""

    def __init__(self, reason: str) -> None:
        """Initialize with a short machine readable reason."""
        super().__init__(reason)
        self.reason = reason


class MontaPermissionError(MontaAuthError):
    """The API application lacks the required scope (charge-transactions)."""


class _UnauthorizedError(MontaError):
    """Internal: HTTP 401 on a data endpoint (token rejected)."""


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TokenState:
    """Access and refresh token as returned by /auth/token and /auth/refresh.

    The tokens themselves are excluded from ``repr`` so they never end up in
    logs or tracebacks.
    """

    access_token: str = field(repr=False)
    access_expires: datetime
    refresh_token: str | None = field(repr=False)
    refresh_expires: datetime | None
    user_id: int | None = None
    application_id: int | None = None

    def access_valid(self, now: datetime) -> bool:
        """Return True if the access token can still be used."""
        return bool(self.access_token) and now < self.access_expires - TOKEN_EXPIRY_MARGIN

    def refresh_valid(self, now: datetime) -> bool:
        """Return True if the refresh token can still be used."""
        return (
            bool(self.refresh_token)
            and self.refresh_expires is not None
            and now < self.refresh_expires - TOKEN_EXPIRY_MARGIN
        )

    def as_storage(self) -> dict[str, Any]:
        """Serialize for Home Assistant's Store."""
        return {
            "access_token": self.access_token,
            "access_expires": self.access_expires.isoformat(),
            "refresh_token": self.refresh_token,
            "refresh_expires": self.refresh_expires.isoformat()
            if self.refresh_expires
            else None,
            "user_id": self.user_id,
            "application_id": self.application_id,
        }

    @classmethod
    def from_storage(cls, data: Mapping[str, Any] | None) -> TokenState | None:
        """Deserialize; returns None for missing or corrupt data."""
        if not isinstance(data, Mapping):
            return None
        access = data.get("access_token")
        access_expires = parse_datetime(data.get("access_expires"))
        if not isinstance(access, str) or access_expires is None:
            return None
        refresh = data.get("refresh_token")
        return cls(
            access_token=access,
            access_expires=access_expires,
            refresh_token=refresh if isinstance(refresh, str) else None,
            refresh_expires=parse_datetime(data.get("refresh_expires")),
            user_id=data.get("user_id") if isinstance(data.get("user_id"), int) else None,
            application_id=data.get("application_id")
            if isinstance(data.get("application_id"), int)
            else None,
        )


def _parse_token_response(body: Any, now: datetime) -> TokenState:
    if not isinstance(body, Mapping):
        raise MontaResponseError(200, None, "token response is not an object")
    access = body.get("accessToken")
    if not isinstance(access, str) or not access:
        raise MontaResponseError(200, None, "token response without accessToken")
    access_expires = parse_datetime(body.get("accessTokenExpirationDate"))
    if access_expires is None:
        # Documented lifetime is 1 hour; be conservative if the field is absent.
        access_expires = now + timedelta(minutes=50)
    refresh = body.get("refreshToken")
    user_id = body.get("userId")
    app_id = body.get("applicationId")
    return TokenState(
        access_token=access,
        access_expires=access_expires,
        refresh_token=refresh if isinstance(refresh, str) and refresh else None,
        refresh_expires=parse_datetime(body.get("refreshTokenExpirationDate")),
        user_id=int(user_id) if isinstance(user_id, int) and not isinstance(user_id, bool) else None,
        application_id=int(app_id) if isinstance(app_id, int) and not isinstance(app_id, bool) else None,
    )


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PageMeta:
    """``MontaPage.Meta``: all five fields are documented as required."""

    current_page: int
    per_page: int
    item_count: int
    total_item_count: int
    total_page_count: int


@dataclass(frozen=True, slots=True)
class ChargesPage:
    """One page of GET /charges."""

    items: list[Mapping[str, Any]]
    meta: PageMeta


def _int_field(meta: Mapping[str, Any], key: str) -> int:
    value = meta.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise MontaResponseError(200, None, f"meta.{key} missing or not an integer")
    if value < 0:
        raise MontaResponseError(200, None, f"meta.{key} is negative")
    return value


def parse_charges_page(body: Any) -> ChargesPage:
    """Validate the documented page shape ``{data: [...], meta: {...}}``."""
    if not isinstance(body, Mapping):
        raise MontaResponseError(200, None, "page is not an object")
    data = body.get("data")
    meta = body.get("meta")
    if not isinstance(data, list) or not isinstance(meta, Mapping):
        raise MontaResponseError(200, None, "page without data/meta")
    return ChargesPage(
        items=list(data),
        meta=PageMeta(
            current_page=_int_field(meta, "currentPage"),
            per_page=_int_field(meta, "perPage"),
            item_count=_int_field(meta, "itemCount"),
            total_item_count=_int_field(meta, "totalItemCount"),
            total_page_count=_int_field(meta, "totalPageCount"),
        ),
    )


def format_api_datetime(value: datetime) -> str:
    """Format as documented: ``yyyy-MM-ddTHH:mm:ssZ`` (UTC, whole seconds)."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_retry_after(value: str | None, now: datetime | None = None) -> float:
    """Parse a Retry-After header (seconds or HTTP date) with sane bounds."""
    seconds: float | None = None
    if value:
        text = value.strip()
        try:
            seconds = float(text)
        except ValueError:
            try:
                when = parsedate_to_datetime(text)
            except (TypeError, ValueError):
                when = None
            if when is not None:
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                seconds = (when - (now or datetime.now(UTC))).total_seconds()
    if seconds is None or seconds != seconds:  # NaN check
        seconds = DEFAULT_RETRY_AFTER_SECONDS
    return float(min(max(seconds, 1.0), MAX_RETRY_AFTER_SECONDS))


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class MontaClient:
    """Minimal, rate-limited Monta Public API client."""

    def __init__(
        self,
        session: ClientSession,
        client_id: str,
        client_secret: str,
        limiter: RateLimiter,
        *,
        tokens: TokenState | None = None,
        on_tokens_updated: Callable[[TokenState | None], Awaitable[None]] | None = None,
        base_url: str = API_BASE_URL,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._client_id = client_id
        self._client_secret = client_secret
        self._limiter = limiter
        self._tokens = tokens
        self._on_tokens_updated = on_tokens_updated
        self._base_url = base_url.rstrip("/")
        self._now = now
        self._token_lock = asyncio.Lock()
        self.token_requests = 0
        self.refresh_requests = 0

    @property
    def tokens(self) -> TokenState | None:
        """Return the current token state."""
        return self._tokens

    @property
    def user_id(self) -> int | None:
        """Monta user id linked to the current token, if known."""
        return self._tokens.user_id if self._tokens else None

    # -- low level -----------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        access_token: str | None = None,
    ) -> Any:
        await self._limiter.acquire()
        headers = {"Accept": "application/json"}
        if access_token is not None:
            headers["Authorization"] = f"Bearer {access_token}"
        url = f"{self._base_url}{path}"
        try:
            async with self._session.request(
                method,
                url,
                params=dict(params) if params else None,
                json=dict(json_body) if json_body is not None else None,
                headers=headers,
                timeout=ClientTimeout(total=API_REQUEST_TIMEOUT),
            ) as resp:
                status = resp.status
                retry_after_header = resp.headers.get("Retry-After")
                text = await resp.text()
        except TimeoutError as err:
            raise MontaConnectionError("Timeout talking to Monta") from err
        except ClientError as err:
            raise MontaConnectionError(f"Connection error: {type(err).__name__}") from err

        if status == 429:
            retry_after = parse_retry_after(retry_after_header, self._now())
            self._limiter.pause(retry_after)
            raise MontaRateLimitError(retry_after)

        body: Any = None
        if text:
            try:
                body = _json_loads(text)
            except ValueError:
                body = None
        if 200 <= status < 300:
            if body is None:
                raise MontaResponseError(status, None, "response is not JSON")
            return body

        error_code = message = None
        if isinstance(body, Mapping):
            error_code = body.get("errorCode") if isinstance(body.get("errorCode"), str) else None
            message = body.get("message") if isinstance(body.get("message"), str) else None
        if status >= 500 or body is None:
            # Gateways/CDNs answer with HTML; never treat that as an auth problem.
            raise MontaServerError(status, error_code, message)
        if status == 401:
            raise _UnauthorizedError(error_code or "UNAUTHORIZED")
        if status == 403:
            if error_code == "ACCESS_FORBIDDEN":
                raise MontaPermissionError("missing_scope")
            raise MontaServerError(status, error_code, message)
        if status == 404:
            raise MontaNotFoundError(status, error_code, message)
        if status == 400:
            raise MontaBadRequestError(status, error_code, message)
        raise MontaApiError(status, error_code, message)

    async def _store_tokens(self, tokens: TokenState | None) -> None:
        self._tokens = tokens
        if self._on_tokens_updated is not None:
            await self._on_tokens_updated(tokens)

    async def _login(self) -> TokenState:
        """POST /auth/token with client credentials."""
        self.token_requests += 1
        try:
            body = await self._request(
                "POST",
                API_TOKEN_PATH,
                json_body={"clientId": self._client_id, "clientSecret": self._client_secret},
            )
        except _UnauthorizedError as err:
            # Documented: 401 APPLICATION_NOT_FOUND for unknown clientId/secret.
            raise MontaAuthError("invalid_credentials") from err
        # A 400 is ambiguous in Monta's API and is deliberately NOT treated as
        # an authentication failure (it propagates as MontaBadRequestError).
        tokens = _parse_token_response(body, self._now())
        await self._store_tokens(tokens)
        return tokens

    async def _refresh(self, refresh_token: str) -> TokenState | None:
        """POST /auth/refresh. Returns None if the refresh token is rejected."""
        self.refresh_requests += 1
        try:
            body = await self._request(
                "POST", API_REFRESH_PATH, json_body={"refreshToken": refresh_token}
            )
        except (_UnauthorizedError, MontaAuthError):
            _LOGGER.debug("Refresh token rejected; falling back to client credentials")
            return None
        except (MontaRateLimitError, MontaConnectionError, MontaResponseError):
            # Transient: do not burn a login on a temporary problem.
            raise
        except MontaApiError as err:
            if err.status is not None and 400 <= err.status < 500:
                # Any other client error means this refresh token cannot be
                # used; client credentials may still work.
                _LOGGER.debug(
                    "Refresh failed with HTTP %s; falling back to client credentials",
                    err.status,
                )
                return None
            raise
        tokens = _parse_token_response(body, self._now())
        if tokens.user_id is None and self._tokens is not None:
            tokens = replace(
                tokens,
                user_id=self._tokens.user_id,
                application_id=tokens.application_id or self._tokens.application_id,
            )
        # Both rotated tokens are persisted immediately.
        await self._store_tokens(tokens)
        return tokens

    async def _access_token(self, *, rejected: str | None = None) -> str:
        """Return a valid access token; only one refresh/login runs at a time.

        ``rejected`` is a token the server just refused: it is never returned
        again, but a token another caller obtained meanwhile is reused.
        """
        async with self._token_lock:
            tokens = self._tokens
            now = self._now()
            if (
                tokens is not None
                and tokens.access_valid(now)
                and tokens.access_token != rejected
            ):
                return tokens.access_token
            if tokens is not None and tokens.refresh_valid(now) and tokens.refresh_token:
                refreshed = await self._refresh(tokens.refresh_token)
                if refreshed is not None:
                    return refreshed.access_token
            return (await self._login()).access_token

    async def _authorized(self, method: str, path: str, **kwargs: Any) -> Any:
        token = await self._access_token()
        try:
            return await self._request(method, path, access_token=token, **kwargs)
        except _UnauthorizedError:
            # Token rejected before its documented expiry: get a new one once.
            token = await self._access_token(rejected=token)
            try:
                return await self._request(method, path, access_token=token, **kwargs)
            except _UnauthorizedError as err:
                raise MontaAuthError("access_token_rejected") from err

    # -- public API ------------------------------------------------------------

    async def async_authenticate(self) -> TokenState:
        """Log in with client credentials (used by the config flow)."""
        async with self._token_lock:
            return await self._login()

    async def async_get_me(self) -> Mapping[str, Any]:
        """GET /auth/me: application info including userId and scopes."""
        body = await self._authorized("GET", API_ME_PATH)
        if not isinstance(body, Mapping):
            raise MontaResponseError(200, None, "auth/me is not an object")
        return body

    async def async_get_user_id(self) -> int:
        """Return the Monta user id the credentials belong to."""
        if self._tokens is None or self._tokens.user_id is None:
            await self._access_token()
        if self._tokens is not None and self._tokens.user_id is not None:
            return self._tokens.user_id
        me = await self.async_get_me()
        user_id = me.get("userId")
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            raise MontaResponseError(200, None, "auth/me without userId")
        if self._tokens is not None:
            await self._store_tokens(replace(self._tokens, user_id=user_id))
        return user_id

    async def async_get_charges(
        self,
        *,
        from_utc: datetime | None,
        to_utc: datetime | None,
        page: int,
        per_page: int = API_MAX_PER_PAGE,
    ) -> ChargesPage:
        """GET /charges for the user's own charges (no chargePointId filter)."""
        if not 1 <= per_page <= API_MAX_PER_PAGE:
            raise ValueError("perPage must be between 1 and 100")
        if page < 0:
            raise ValueError("page starts at 0")
        params: dict[str, Any] = {"page": page, "perPage": per_page}
        if from_utc is not None:
            params["fromDate"] = format_api_datetime(from_utc)
        if to_utc is not None:
            params["toDate"] = format_api_datetime(to_utc)
        body = await self._authorized("GET", API_CHARGES_PATH, params=params)
        return parse_charges_page(body)

    async def async_get_charge(self, charge_id: int) -> Mapping[str, Any]:
        """GET /charges/{chargeId}."""
        body = await self._authorized("GET", f"{API_CHARGES_PATH}/{int(charge_id)}")
        if not isinstance(body, Mapping):
            raise MontaResponseError(200, None, "charge is not an object")
        return body


def scopes_allow_charges(me: Mapping[str, Any]) -> bool:
    """Return True if /auth/me lists the charge-transactions (or all) scope."""
    scopes = me.get("scopes")
    if not isinstance(scopes, list):
        # Unknown: let the test request decide.
        return True
    normalized = {str(scope).strip().lower() for scope in scopes}
    return REQUIRED_SCOPE in normalized or SCOPE_ALL in normalized
