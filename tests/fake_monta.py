"""In-memory fake of the documented Monta Public API endpoints used by the integration.

Implements only documented behaviour: POST /auth/token, POST /auth/refresh,
GET /auth/me, GET /charges (createdAt filter, newest first, page from 0,
perPage ≤ 100, meta block) and GET /charges/{id}. Failures (429, 5xx, network
errors, inconsistent pages) are injected explicitly by tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import math
from typing import Any
from urllib.parse import urlparse

from aiohttp import ClientConnectionError

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret"
USER_ID = 4242


def iso(value: datetime | None) -> str | None:
    """Format like Monta (UTC, Z suffix)."""
    if value is None:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    """Parse a fromDate/toDate parameter."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def make_charge(
    charge_id: int,
    *,
    created_at: datetime,
    started_at: datetime | None = None,
    stopped_at: datetime | None = None,
    kwh: str | None = "10.00",
    price: str | None = "35.00",
    currency: str | None = "DKK",
    state: str = "completed",
    updated_at: datetime | None = None,
    stop_reason: str | None = None,
) -> dict[str, Any]:
    """Build a charge object shaped like the documented ``Charge`` schema."""
    payload: dict[str, Any] = {
        "id": charge_id,
        "chargePointId": 7000 + charge_id % 50,
        "createdAt": iso(created_at),
        "updatedAt": iso(updated_at or stopped_at or created_at),
        "startedAt": iso(started_at),
        "stoppedAt": iso(stopped_at),
        "state": state,
        "consumedKwh": None if kwh is None else Decimal(kwh),
        "price": None if price is None else Decimal(price),
        "cost": None,
        "currency": None
        if currency is None
        else {"identifier": currency, "name": currency, "decimals": 2},
        "stopReason": stop_reason,
    }
    return payload




class _RawNumber(float):
    """Float subclass whose repr is the exact decimal text (json.dumps uses repr)."""

    def __new__(cls, text: str) -> _RawNumber:
        obj = super().__new__(cls, float(text))
        obj._text = text  # type: ignore[attr-defined]
        return obj

    def __repr__(self) -> str:
        return self._text  # type: ignore[attr-defined]


def dumps(body: Any) -> str:
    """JSON with exact decimals."""
    return json.dumps(_convert(body))


def _convert(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _RawNumber(format(value, "f"))
    if isinstance(value, dict):
        return {key: _convert(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_convert(item) for item in value]
    return value


class _FakeContent:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, size: int):
        for start in range(0, len(self._data), size):
            yield self._data[start : start + size]


class FakeResponse:
    """Minimal aiohttp response stand-in."""

    def __init__(self, status: int, body: Any = None, headers: dict[str, str] | None = None,
                 text: str | None = None, url: str = "", charset: str | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self.url = url
        self.charset = charset
        if text is not None:
            self._text = text
        elif body is None:
            self._text = ""
        else:
            self._text = dumps(body)

    async def text(self) -> str:
        return self._text

    @property
    def content(self) -> _FakeContent:
        return _FakeContent(self._text.encode(self.charset or "utf-8"))


class _RequestContext:
    def __init__(self, server: FakeMonta, method: str, url: str, params: dict | None,
                 json_body: dict | None, headers: dict | None, allow_redirects: bool = True) -> None:
        self._server = server
        self._args = (method, url, params or {}, json_body, headers or {})
        self._allow_redirects = allow_redirects

    async def __aenter__(self) -> FakeResponse:
        return self._server.handle(*self._args, allow_redirects=self._allow_redirects)

    async def __aexit__(self, *exc: object) -> None:
        return None


@dataclass
class Injected:
    """A queued failure for the next matching request."""

    path_prefix: str
    response: FakeResponse | None = None
    exception: BaseException | None = None


@dataclass
class FakeMonta:
    """The fake server. Use ``session`` as the aiohttp ClientSession."""

    user_id: int = USER_ID
    client_id: str = CLIENT_ID
    client_secret: str = CLIENT_SECRET
    scopes: list[str] = field(default_factory=lambda: ["charge-transactions"])
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    include_user_id_in_token: bool = True
    charges: dict[int, dict[str, Any]] = field(default_factory=dict)
    requests: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    # Bearer tokens sent with requests, in order (to check which were reused).
    bearers: list[str] = field(default_factory=list)
    injected: list[Injected] = field(default_factory=list)
    before_page: Callable[[dict[str, Any]], None] | None = None
    access_tokens: dict[str, datetime] = field(default_factory=dict)
    refresh_tokens: dict[str, datetime] = field(default_factory=dict)
    token_counter: int = 0
    revoked: bool = False
    # The public norlys.dk surcharge page (None: answer 404).
    norlys_page: str | None = None
    norlys_status: int = 200
    norlys_url: str | None = None
    norlys_exception: BaseException | None = None
    norlys_redirects_followed: int = 0
    norlys_requests: int = 0

    # -- test helpers ----------------------------------------------------------------

    @property
    def session(self) -> FakeMonta:
        return self

    def add(self, *charges: dict[str, Any]) -> None:
        for charge in charges:
            self.charges[charge["id"]] = charge

    def inject(self, path_prefix: str, *, status: int | None = None, body: Any = None,
               headers: dict[str, str] | None = None, text: str | None = None,
               exception: BaseException | None = None, times: int = 1) -> None:
        for _ in range(times):
            response = None if exception else FakeResponse(status or 500, body, headers, text)
            self.injected.append(Injected(path_prefix, response, exception))

    def count(self, path_prefix: str, method: str | None = None) -> int:
        return sum(
            1 for m, path, _ in self.requests
            if path.startswith(path_prefix) and (method is None or m == method)
        )

    def expire_access_tokens(self) -> None:
        self.access_tokens.clear()

    # -- aiohttp-like API --------------------------------------------------------------

    def request(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None,
                headers: dict | None = None, timeout: Any = None,
                allow_redirects: bool = True) -> _RequestContext:
        return _RequestContext(self, method, url, params, json, headers, allow_redirects)

    # -- routing -----------------------------------------------------------------------

    def handle(self, method: str, url: str, params: dict[str, Any], json_body: dict | None,
               headers: dict[str, str], *, allow_redirects: bool = True) -> FakeResponse:
        if urlparse(url).hostname in ("norlys.dk", "www.norlys.dk"):
            # Not a Monta request: kept out of ``requests``.
            self.norlys_requests += 1
            if self.norlys_exception is not None:
                raise self.norlys_exception
            if self.norlys_page is None:
                return FakeResponse(404, text="not found", url=url)
            if self.norlys_url is not None and not allow_redirects:
                # ``norlys_url`` is where the page redirects to.
                return FakeResponse(301, text="", url=url, headers={"Location": self.norlys_url})
            if self.norlys_url is not None:
                self.norlys_redirects_followed += 1
            return FakeResponse(
                self.norlys_status, text=self.norlys_page, url=self.norlys_url or url,
                headers={"Content-Type": "text/html; charset=utf-8"}, charset="utf-8",
            )
        path = urlparse(url).path.removeprefix("/api/v1")
        self.requests.append((method, path, dict(params)))
        if "Authorization" in headers:
            self.bearers.append(headers["Authorization"].removeprefix("Bearer "))
        for index, item in enumerate(self.injected):
            if path.startswith(item.path_prefix):
                del self.injected[index]
                if item.exception is not None:
                    raise item.exception
                assert item.response is not None
                return item.response
        if method == "POST" and path == "/auth/token":
            return self._token(json_body or {})
        if method == "POST" and path == "/auth/refresh":
            return self._refresh(json_body or {})
        token_error = self._check_bearer(headers)
        if token_error is not None:
            return token_error
        if method == "GET" and path == "/auth/me":
            return FakeResponse(200, {
                "id": 1, "userId": self.user_id, "name": "test app",
                "clientId": self.client_id, "scopes": self.scopes,
            })
        if method == "GET" and path == "/charges":
            return self._charges(params)
        if method == "GET" and path.startswith("/charges/"):
            if "charge-transactions" not in self.scopes and "all" not in self.scopes:
                return FakeResponse(403, {"errorCode": "ACCESS_FORBIDDEN", "message": "scope"})
            charge = self.charges.get(int(path.rsplit("/", 1)[1]))
            if charge is None:
                return FakeResponse(404, {"errorCode": "RESOURCE_NOT_FOUND", "message": "not found"})
            return FakeResponse(200, charge)
        return FakeResponse(404, {"errorCode": "RESOURCE_NOT_FOUND", "message": path})

    def _issue(self) -> dict[str, Any]:
        self.token_counter += 1
        now = self.now()
        access = f"access-{self.client_id}-{self.token_counter}"
        refresh = f"refresh-{self.client_id}-{self.token_counter}"
        self.access_tokens[access] = now + timedelta(hours=1)
        self.refresh_tokens[refresh] = now + timedelta(days=30)
        body: dict[str, Any] = {
            "applicationId": 99,
            "accessToken": access,
            "accessTokenExpirationDate": iso(now + timedelta(hours=1)),
            "refreshToken": refresh,
            "refreshTokenExpirationDate": iso(now + timedelta(days=30)),
        }
        if self.include_user_id_in_token:
            body["userId"] = self.user_id
        return body

    def _token(self, body: dict[str, Any]) -> FakeResponse:
        if (
            self.revoked
            or body.get("clientId") != self.client_id
            or body.get("clientSecret") != self.client_secret
        ):
            return FakeResponse(401, {"errorCode": "APPLICATION_NOT_FOUND", "message": "no app"})
        return FakeResponse(200, self._issue())

    def _refresh(self, body: dict[str, Any]) -> FakeResponse:
        token = body.get("refreshToken")
        expires = self.refresh_tokens.pop(token, None)  # rotation: single use
        if self.revoked or expires is None or expires <= self.now():
            return FakeResponse(401, {"errorCode": "INVALID_ACCESS_TOKEN", "message": "refresh"})
        return FakeResponse(200, self._issue())

    def _check_bearer(self, headers: dict[str, str]) -> FakeResponse | None:
        auth = headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        expires = self.access_tokens.get(token)
        if self.revoked or expires is None or expires <= self.now():
            return FakeResponse(401, {"errorCode": "INVALID_ACCESS_TOKEN", "message": "token"})
        return None

    def _charges(self, params: dict[str, Any]) -> FakeResponse:
        if "charge-transactions" not in self.scopes and "all" not in self.scopes:
            return FakeResponse(403, {"errorCode": "ACCESS_FORBIDDEN", "message": "scope"})
        assert "chargePointId" not in params, "the integration must not filter by charge point"
        page = int(params.get("page", 0))
        per_page = int(params.get("perPage", 10))
        if not 1 <= per_page <= 100 or page < 0:
            return FakeResponse(400, {"errorCode": "BAD_REQUEST", "message": "paging"})
        if self.before_page is not None:
            self.before_page(params)
        lo = parse_iso(params["fromDate"]) if "fromDate" in params else None
        hi = parse_iso(params["toDate"]) if "toDate" in params else None
        items = []
        for charge in self.charges.values():
            created = parse_iso(charge["createdAt"])
            if lo is not None and created < lo:
                continue
            if hi is not None and created > hi:
                continue
            items.append(charge)
        items.sort(key=lambda c: (c["createdAt"], c["id"]), reverse=True)
        total = len(items)
        pages = math.ceil(total / per_page) if total else 0
        data = items[page * per_page : (page + 1) * per_page]
        return FakeResponse(200, {
            "data": data,
            "meta": {
                "currentPage": page,
                "perPage": per_page,
                "itemCount": len(data),
                "totalItemCount": total,
                "totalPageCount": pages,
            },
        })


def connection_error() -> BaseException:
    """A network failure as raised by aiohttp."""
    return ClientConnectionError("simulated network failure")


class MultiMonta:
    """Routes requests to one of several fake accounts (account separation tests)."""

    def __init__(self, *servers: FakeMonta) -> None:
        self.servers = list(servers)

    @property
    def session(self) -> MultiMonta:
        return self

    def request(self, method: str, url: str, *, params: dict | None = None, json: dict | None = None,
                headers: dict | None = None, timeout: Any = None) -> _RequestContext:
        server = self._route(url, json or {}, headers or {})
        return _RequestContext(server, method, url, params, json, headers)

    def _route(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> FakeMonta:
        path = urlparse(url).path
        if path.endswith("/auth/token"):
            for server in self.servers:
                if body.get("clientId") == server.client_id:
                    return server
        elif path.endswith("/auth/refresh"):
            for server in self.servers:
                if body.get("refreshToken") in server.refresh_tokens:
                    return server
        else:
            token = headers.get("Authorization", "").removeprefix("Bearer ")
            for server in self.servers:
                if token in server.access_tokens:
                    return server
        return self.servers[0]
