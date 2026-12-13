"""Monta client and rate limiter tests against the in-memory fake API."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.norlys_public_charging.api import (
    MontaAuthError,
    MontaBadRequestError,
    MontaClient,
    MontaConnectionError,
    MontaNotFoundError,
    MontaPermissionError,
    MontaRateLimitError,
    MontaServerError,
    TokenState,
    parse_retry_after,
    scopes_allow_charges,
)
from custom_components.norlys_public_charging.ratelimit import RateLimiter

from . import fake_monta
from .fake_monta import CLIENT_ID, CLIENT_SECRET, USER_ID, FakeMonta, connection_error, make_charge
from .helpers import FakeClock, utc


class FakeTime:
    """Monotonic clock plus a sleep that only advances the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _client(server: FakeMonta, *, limiter: RateLimiter | None = None,
            tokens: TokenState | None = None, stored: list[Any] | None = None,
            clock: FakeClock | None = None, secret: str = CLIENT_SECRET) -> MontaClient:
    async def on_tokens(state: TokenState | None) -> None:
        if stored is not None:
            stored.append(state)

    kwargs: dict[str, Any] = {}
    if clock is not None:
        kwargs["now"] = clock
    return MontaClient(
        server.session,  # type: ignore[arg-type]
        CLIENT_ID,
        secret,
        limiter or RateLimiter(100),
        tokens=tokens,
        on_tokens_updated=on_tokens,
        **kwargs,
    )


async def test_login_and_user_id() -> None:
    server = FakeMonta()
    stored: list[Any] = []
    client = _client(server, stored=stored)
    assert await client.async_get_user_id() == USER_ID
    assert server.count("/auth/token") == 1
    assert stored and stored[-1].refresh_token


async def test_user_id_from_auth_me_when_token_lacks_it() -> None:
    server = FakeMonta(include_user_id_in_token=False)
    client = _client(server)
    assert await client.async_get_user_id() == USER_ID
    assert server.count("/auth/me") == 1


async def test_invalid_credentials_raise_auth_error() -> None:
    server = FakeMonta()
    client = _client(server, secret="wrong")
    with pytest.raises(MontaAuthError):
        await client.async_authenticate()


async def test_400_at_login_is_not_an_auth_error() -> None:
    server = FakeMonta()
    server.inject("/auth/token", status=400, body={"errorCode": "BAD_REQUEST", "message": "x"})
    client = _client(server)
    with pytest.raises(MontaBadRequestError):
        await client.async_authenticate()


async def test_refresh_rotates_and_persists_both_tokens() -> None:
    clock = FakeClock(utc(2026, 11, 1, 12))
    server = FakeMonta(now=clock)
    stored: list[TokenState | None] = []
    client = _client(server, stored=stored, clock=clock)
    await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    first = client.tokens
    assert first is not None
    clock.advance(minutes=59)  # inside the refresh margin
    await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    second = client.tokens
    assert second is not None
    assert server.count("/auth/refresh") == 1
    assert second.access_token != first.access_token
    assert second.refresh_token != first.refresh_token
    assert stored[-1] == second
    assert second.user_id == USER_ID
    # The old refresh token was single-use on the server.
    assert first.refresh_token not in server.refresh_tokens


async def test_rejected_refresh_falls_back_to_login() -> None:
    clock = FakeClock(utc(2026, 11, 1, 12))
    server = FakeMonta(now=clock)
    client = _client(server, clock=clock)
    await client.async_authenticate()
    server.refresh_tokens.clear()  # e.g. revoked by Monta
    clock.advance(minutes=59)
    await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert server.count("/auth/refresh") == 1
    assert server.count("/auth/token") == 2


async def test_concurrent_requests_refresh_once() -> None:
    clock = FakeClock(utc(2026, 11, 1, 12))
    server = FakeMonta(now=clock)
    client = _client(server, clock=clock)
    await client.async_authenticate()
    clock.advance(minutes=59)
    await asyncio.gather(
        *(client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1) for _ in range(5))
    )
    assert server.count("/auth/refresh") == 1
    assert server.count("/auth/token") == 1


async def test_rejected_access_token_is_renewed_once() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    server.expire_access_tokens()
    page = await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert page.meta.total_item_count == 0
    assert server.count("/auth/refresh") == 1


async def test_concurrent_rejections_renew_the_token_once() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    server.expire_access_tokens()
    await asyncio.gather(
        *(client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1) for _ in range(5))
    )
    # Every caller got a 401 for the same token; only one renewal is made.
    assert server.count("/auth/refresh") == 1
    assert server.count("/auth/token") == 1


async def test_late_rejection_reuses_a_token_renewed_meanwhile() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    old = client.tokens.access_token
    server.expire_access_tokens()
    gate = asyncio.Event()
    original = fake_monta._RequestContext.__aenter__

    async def slow_second_caller(self: Any) -> Any:
        _method, url, params, _json, headers = self._args
        if url.endswith("/charges") and params.get("perPage") == 2 and not gate.is_set():
            await gate.wait()  # still in flight with the old token
        return await original(self)

    with patch.object(fake_monta._RequestContext, "__aenter__", slow_second_caller):
        late = asyncio.ensure_future(
            client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=2)
        )
        await asyncio.sleep(0)
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
        assert server.count("/auth/refresh") == 1
        gate.set()
        await late
    # The late 401 was for the old token: the renewed one is reused, not
    # refreshed (or logged in) once more.
    assert server.count("/auth/refresh") == 1
    assert server.count("/auth/token") == 1
    assert server.bearers.count(old) == 2
    assert server.bearers[-1] == client.tokens.access_token


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (403, {"errorCode": "FORBIDDEN", "message": "refresh not allowed"}),
        (404, {"errorCode": "RESOURCE_NOT_FOUND", "message": "unknown token"}),
        (409, {"errorCode": "CONFLICT", "message": "already used"}),
    ],
)
async def test_refresh_client_errors_fall_back_to_login(status: int, body: dict[str, Any]) -> None:
    clock = FakeClock(utc(2026, 11, 1, 12))
    server = FakeMonta(now=clock)
    client = _client(server, clock=clock)
    await client.async_authenticate()
    clock.advance(minutes=59)
    server.inject("/auth/refresh", status=status, body=body)
    await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert server.count("/auth/refresh") == 1
    assert server.count("/auth/token") == 2


async def test_temporary_refresh_failure_does_not_log_in_again() -> None:
    clock = FakeClock(utc(2026, 11, 1, 12))
    server = FakeMonta(now=clock)
    client = _client(server, clock=clock)
    await client.async_authenticate()
    clock.advance(minutes=59)
    server.inject("/auth/refresh", status=503, body={})
    with pytest.raises(MontaServerError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert server.count("/auth/token") == 1


def test_token_state_repr_hides_tokens() -> None:
    state = TokenState(
        access_token="secret-access",
        access_expires=utc(2026, 11, 1, 13),
        refresh_token="secret-refresh",
        refresh_expires=utc(2026, 12, 1),
        user_id=USER_ID,
    )
    text = repr(state)
    assert "secret-access" not in text and "secret-refresh" not in text
    assert "access_expires" in text


async def test_revoked_application_raises_auth_error() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    server.revoked = True
    with pytest.raises(MontaAuthError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)


async def test_missing_scope() -> None:
    server = FakeMonta(scopes=["charge-points"])
    client = _client(server)
    with pytest.raises(MontaPermissionError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert scopes_allow_charges({"scopes": ["charge-points"]}) is False
    assert scopes_allow_charges({"scopes": ["all"]}) is True


async def test_network_error_is_a_connection_error_not_auth() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    server.inject("/charges", exception=connection_error())
    with pytest.raises(MontaConnectionError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)


async def test_gateway_html_error_is_a_server_error() -> None:
    server = FakeMonta()
    client = _client(server)
    await client.async_authenticate()
    server.inject("/charges", status=502, text="<html>bad gateway</html>")
    with pytest.raises(MontaServerError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    server.inject("/charges", status=401, text="<html>proxy</html>")
    with pytest.raises(MontaServerError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)


async def test_429_pauses_the_limiter_without_busy_loop() -> None:
    fake_time = FakeTime()
    limiter = RateLimiter(10, clock=fake_time.clock, sleep=fake_time.sleep)
    server = FakeMonta()
    client = _client(server, limiter=limiter)
    await client.async_authenticate()
    server.inject("/charges", status=429, body={"message": "slow down"}, headers={"Retry-After": "42"})
    with pytest.raises(MontaRateLimitError) as err:
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert err.value.retry_after == 42
    # The next request sleeps once for the remaining pause instead of spinning.
    await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=1)
    assert fake_time.sleeps == [pytest.approx(42)]


async def test_get_single_charge_and_404() -> None:
    server = FakeMonta()
    server.add(make_charge(5, created_at=utc(2026, 11, 2, 8)))
    client = _client(server)
    assert (await client.async_get_charge(5))["id"] == 5
    with pytest.raises(MontaNotFoundError):
        await client.async_get_charge(6)


async def test_paging_parameters_are_validated() -> None:
    client = _client(FakeMonta())
    with pytest.raises(ValueError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=0, per_page=101)
    with pytest.raises(ValueError):
        await client.async_get_charges(from_utc=None, to_utc=None, page=-1)


async def test_date_filter_format_and_decimal_parsing() -> None:
    server = FakeMonta()
    server.add(make_charge(1, created_at=utc(2026, 11, 2, 8), kwh="22.69", price="79.69"))
    client = _client(server)
    page = await client.async_get_charges(
        from_utc=utc(2026, 11, 1), to_utc=utc(2026, 11, 30, 12, 0, 0), page=0, per_page=100
    )
    _, _, params = server.requests[-1]
    assert params["fromDate"] == "2026-11-01T00:00:00Z"
    assert params["toDate"] == "2026-11-30T12:00:00Z"
    assert str(page.items[0]["consumedKwh"]) == "22.69"


def test_parse_retry_after() -> None:
    assert parse_retry_after("30") == 30
    assert parse_retry_after(None) == 60
    assert parse_retry_after("nonsense") == 60
    assert parse_retry_after("0") == 1
    assert parse_retry_after("999999") == 3600
    now = utc(2026, 11, 1, 12)
    http_date = "Sun, 01 Nov 2026 12:02:00 GMT"
    assert parse_retry_after(http_date, now) == 120


async def test_rate_limiter_sliding_window() -> None:
    fake_time = FakeTime()
    limiter = RateLimiter(3, clock=fake_time.clock, sleep=fake_time.sleep)
    for _ in range(3):
        await limiter.acquire()
    assert fake_time.sleeps == []
    await limiter.acquire()
    assert fake_time.sleeps == [pytest.approx(60)]
    limiter.set_max_requests(1)
    await limiter.acquire()
    assert len(fake_time.sleeps) == 2
    assert limiter.as_dict()["total_requests"] == 5


async def test_rate_limiter_cancellation_propagates() -> None:
    limiter = RateLimiter(1, period=3600)
    await limiter.acquire()
    task = asyncio.ensure_future(limiter.acquire())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_token_state_storage_roundtrip() -> None:
    state = TokenState(
        access_token="a",
        access_expires=utc(2026, 11, 1, 13),
        refresh_token="r",
        refresh_expires=utc(2026, 12, 1, 12),
        user_id=USER_ID,
    )
    assert TokenState.from_storage(state.as_storage()) == state
    assert TokenState.from_storage({"bogus": True}) is None
    assert state.access_valid(utc(2026, 11, 1, 12))
    assert not state.access_valid(utc(2026, 11, 1, 13) - timedelta(seconds=60))
