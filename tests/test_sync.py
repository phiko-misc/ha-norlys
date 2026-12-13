"""Sync engine tests: rolling window, resumable background jobs, failures."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from custom_components.norlys_public_charging.api import (
    MontaAuthError,
    MontaClient,
    MontaConnectionError,
)
from custom_components.norlys_public_charging.archive import KIND_FULL_CHECK, Archive
from custom_components.norlys_public_charging.billing import (
    ISSUE_UNREADABLE_ITEMS,
    month_bounds_utc,
)
from custom_components.norlys_public_charging.history import available_months, month_detail
from custom_components.norlys_public_charging.ratelimit import RateLimiter
from custom_components.norlys_public_charging.snapshot import build_snapshot
from custom_components.norlys_public_charging.sync import (
    ERROR_INCONSISTENT,
    IMPORT_COMPLETE,
    META_FULL_LAST,
    META_FULL_RUN,
    META_IMPORT_STATE,
    PaginationError,
    SyncEngine,
)

from .fake_monta import CLIENT_ID, CLIENT_SECRET, FakeMonta, connection_error, make_charge
from .helpers import CPH, FakeClock, run_blocking, utc


class Env:
    """Archive + fake server + engine with a controllable clock."""

    def __init__(self, tmp_path: Path, start: datetime) -> None:
        self.clock = FakeClock(start)
        self.server = FakeMonta(now=self.clock)
        self.path = tmp_path / "archive.sqlite3"
        self.archive = Archive(self.path, "acct")
        self.changes = 0
        self.auth_failures = 0
        self.sleeps: list[float] = []
        self.engine: SyncEngine

    async def open(self) -> None:
        await run_blocking(self.archive.open)
        self.engine = self.new_engine()

    def new_engine(self) -> SyncEngine:
        client = MontaClient(
            self.server.session,  # type: ignore[arg-type]
            CLIENT_ID,
            CLIENT_SECRET,
            RateLimiter(10_000, clock=self._monotonic, sleep=self._sleep),
            now=self.clock,
        )

        def on_change(_stats: Any) -> None:
            self.changes += 1

        def on_auth_failed() -> None:
            self.auth_failures += 1

        return SyncEngine(
            self.archive, client, CPH, run_blocking, now=self.clock,
            on_change=on_change, on_auth_failed=on_auth_failed,
        )

    def _monotonic(self) -> float:
        return self.clock().timestamp()

    async def _sleep(self, seconds: float) -> None:
        # The limiter's waits advance the fake clock instead of real time.
        self.sleeps.append(seconds)
        self.clock.advance(seconds=seconds)

    async def close(self) -> None:
        await run_blocking(self.archive.close)

    async def drain(self, max_steps: int = 5000) -> int:
        """Run background steps until there is nothing left to do."""
        for step in range(max_steps):
            if not await self.engine._step():
                return step
        raise AssertionError("background work did not finish")

    async def meta(self) -> dict[str, Any]:
        return await run_blocking(self.archive.get_all_meta)

    async def count(self) -> int:
        return (await run_blocking(self.archive.counts))["total"]


@pytest.fixture
async def env(tmp_path: Path) -> Env:
    environment = Env(tmp_path, utc(2026, 11, 20, 12))
    await environment.open()
    yield environment
    await environment.close()


def _history(server: FakeMonta, first: datetime, months: int, per_month: int, start_id: int = 1) -> int:
    """Add synthetic completed charges spread over ``months`` months."""
    charge_id = start_id
    year, month = first.year, first.month
    for _ in range(months):
        for index in range(per_month):
            created = datetime(year, month, 1 + index % 18, 7, 0, tzinfo=first.tzinfo) + timedelta(
                minutes=index
            )
            server.add(
                make_charge(
                    charge_id,
                    created_at=created,
                    started_at=created + timedelta(minutes=1),
                    stopped_at=created + timedelta(hours=2),
                    kwh="10.5",
                    price="36.75",
                )
            )
            charge_id += 1
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return charge_id - start_id


# ---------------------------------------------------------------------------
# Rolling sync
# ---------------------------------------------------------------------------


async def test_rolling_sync_paginates_fixed_window(env: Env) -> None:
    added = _history(env.server, utc(2026, 10, 1), 2, 120)
    stats = await env.engine.async_rolling_sync()
    assert stats.inserted == added
    charge_requests = [p for m, path, p in env.server.requests if path == "/charges"]
    assert len(charge_requests) == 3  # 240 charges, 100 per page
    # Fixed window: start of the previous local month until "now", same on every page.
    assert {p["fromDate"] for p in charge_requests} == {"2026-09-30T22:00:00Z"}
    assert {p["toDate"] for p in charge_requests} == {"2026-11-20T12:00:00Z"}
    assert [p["page"] for p in charge_requests] == [0, 1, 2]
    meta = await env.meta()
    assert meta["last_rolling_success"] == "2026-11-20T12:00:00+00:00"


async def test_rolling_sync_restarts_when_pages_change(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 150)
    calls = {"n": 0}

    def before_page(params: dict[str, Any]) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # a new charge appears between page 0 and page 1
            env.server.add(make_charge(5000, created_at=utc(2026, 11, 20, 11)))

    env.server.before_page = before_page
    stats = await env.engine.async_rolling_sync()
    assert stats.inserted == 151
    assert await env.count() == 151


async def test_rolling_sync_gives_up_on_persistent_inconsistency(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 150)
    counter = {"id": 10_000}

    def before_page(params: dict[str, Any]) -> None:
        counter["id"] += 1
        env.server.add(make_charge(counter["id"], created_at=utc(2026, 11, 20, 11)))

    env.server.before_page = before_page
    with pytest.raises(PaginationError):
        await env.engine.async_rolling_sync()
    assert await env.count() == 0  # nothing partial was committed


async def test_rolling_sync_network_error_keeps_archive(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 5)
    await env.engine.async_rolling_sync()
    env.server.inject("/charges", exception=connection_error())
    with pytest.raises(MontaConnectionError):
        await env.engine.async_rolling_sync()
    assert env.engine.status.last_error == "connection"
    assert await env.count() == 5


async def test_rolling_sync_auth_error(env: Env) -> None:
    env.server.revoked = True
    with pytest.raises(MontaAuthError):
        await env.engine.async_rolling_sync()
    assert env.engine.status.auth_failed


async def test_month_change_closes_previous_month(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 3)
    env.clock.value = utc(2026, 11, 30, 23, 5)  # 00:05 local on 1 December
    await env.engine.async_rolling_sync()
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-11"].verified_closed is True
    assert windows["2026-12"].verified_closed is False


# ---------------------------------------------------------------------------
# Initial import
# ---------------------------------------------------------------------------


async def test_import_many_years_with_bounded_requests(env: Env) -> None:
    added = _history(env.server, utc(2020, 1, 1), 83, 4)  # Jan 2020 – Nov 2026
    steps = await env.drain()
    assert await env.count() == added
    meta = await env.meta()
    assert meta[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert meta["import_oldest_window"] == "2020-01"
    # One request per step: the import never fetched more than one page at a time.
    charge_requests = env.server.count("/charges", "GET")
    assert charge_requests <= steps
    # Every request used a fixed window of at most one month (plus discovery).
    windows = [p for m, path, p in env.server.requests if path == "/charges" and p["perPage"] == 100]
    for params in windows:
        start = datetime.strptime(params["fromDate"], "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(params["toDate"], "%Y-%m-%dT%H:%M:%SZ")
        assert end - start <= timedelta(days=31, hours=1)
    # The rolling sync afterwards only asks for the bounded recent window.
    env.server.requests.clear()
    await env.engine.async_rolling_sync()
    rolling = [p for m, path, p in env.server.requests if path == "/charges"]
    assert len(rolling) == 1 and rolling[0]["fromDate"] == "2026-09-30T22:00:00Z"


async def test_import_resumes_after_restart(env: Env) -> None:
    added = _history(env.server, utc(2026, 9, 1), 3, 230)  # 3 pages per month
    for _ in range(3):  # discovery + first two pages of the newest month
        await env.engine._step()
    assert await env.count() == 0  # nothing committed before a window is complete
    jobs = await run_blocking(env.archive.active_jobs)
    assert any(job.next_page == 2 for job in jobs)
    # "Restart": a new engine and client on the same archive.
    env.engine = env.new_engine()
    await env.drain()
    assert await env.count() == added
    # The resumed job continued at page 2 instead of starting over.
    pages = [p["page"] for m, path, p in env.server.requests
             if path == "/charges" and p.get("fromDate") == "2026-10-31T23:00:00Z"]
    assert pages[:3] == [0, 1, 2]


async def test_import_restarts_window_on_duplicate_ids(env: Env) -> None:
    added = _history(env.server, utc(2026, 11, 1), 1, 150)
    original = env.server._charges
    state = {"done": False}

    def duplicating(params: dict[str, Any]):  # type: ignore[no-untyped-def]
        response = original(params)
        if params.get("page") == 1 and params.get("perPage") == 100 and not state["done"]:
            state["done"] = True
            body = response._text
            first_page = original({**params, "page": 0})
            # Replace page 1 by a copy of page 0 items (same ids twice), keep meta.
            import json

            data = json.loads(body)
            data["data"] = json.loads(first_page._text)["data"][: len(data["data"])]
            response._text = json.dumps(data)
        return response

    env.server._charges = duplicating  # type: ignore[method-assign]
    await env.drain()
    assert state["done"]
    assert await env.count() == 0  # the inconsistent pass was not committed
    # The error names the problem, not the duplicated charge id.
    assert env.engine.status.last_background_error == f"{ERROR_INCONSISTENT}:duplicate_id"
    env.clock.advance(seconds=31)  # restarted jobs wait briefly before the next pass
    await env.drain()
    assert await env.count() == added


async def test_background_429_defers_without_spinning(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 5)
    await env.engine._step()  # discovery
    env.server.inject("/charges", status=429, body={"message": "slow"}, headers={"Retry-After": "120"})
    assert await env.engine._step()
    assert env.engine.status.rate_limited_until == utc(2026, 11, 20, 12, 2)
    requests_before = len(env.server.requests)
    # Until the pause is over, no job is due: the worker idles instead of polling.
    assert not await env.engine._step()
    assert len(env.server.requests) == requests_before
    earliest = await run_blocking(env.archive.earliest_not_before)
    assert earliest == utc(2026, 11, 20, 12, 2)
    env.clock.advance(seconds=121)
    await env.drain()
    assert await env.count() == 5


async def test_background_network_errors_back_off(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 5)
    await env.engine._step()
    env.server.inject("/charges", exception=connection_error())
    await env.engine._step()
    assert env.engine.status.last_background_error == "connection"
    assert not await env.engine._step()  # backing off
    env.clock.advance(minutes=2)
    await env.drain()
    assert await env.count() == 5


async def _until(predicate: Any, attempts: int = 500) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def test_background_auth_failure_pauses_then_retries(env: Env) -> None:
    env.server.revoked = True
    task = asyncio.create_task(env.engine.async_run_background())
    try:
        await _until(lambda: env.auth_failures == 1)
        assert env.engine.status.auth_failed
        # Paused, not stopped: a temporary 401 must not end background work.
        requests = len(env.server.requests)
        await asyncio.sleep(0.05)
        assert not task.done()
        assert len(env.server.requests) == requests
        env.server.revoked = False
        env.engine.wake()
        await _until(lambda: env.server.count("/charges") > 0)
        assert env.auth_failures == 1
    finally:
        env.engine.stop()
        await asyncio.wait_for(task, 5)


async def test_unexpected_error_does_not_stop_the_background_worker(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    original = env.archive.earliest_not_before
    calls = {"n": 0}

    def disk_error_once() -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return original()

    env.archive.earliest_not_before = disk_error_once  # type: ignore[method-assign]
    task = asyncio.create_task(env.engine.async_run_background())
    try:
        await _until(lambda: env.engine.status.last_background_error == "unexpected")
        assert "Unexpected error in background sync" in caplog.text
        await asyncio.sleep(0.1)
        # Still running, and backing off instead of retrying at once.
        assert not task.done()
        assert calls["n"] == 1
        env.engine.wake()
        await _until(lambda: calls["n"] >= 2)
        assert not task.done()
    finally:
        env.engine.stop()
        await asyncio.wait_for(task, 5)


def _break_window(env: Env, month: str, per_page: int = 100) -> dict[str, bool]:
    """Make every pass over one month's window inconsistent (wrong total)."""
    original = env.server._charges
    start = month_bounds_utc(month, CPH)[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    state = {"broken": True}

    def broken(params: dict[str, Any]):  # type: ignore[no-untyped-def]
        response = original(params)
        if (
            state["broken"]
            and params.get("fromDate") == start
            and int(params.get("perPage", 0)) == per_page
        ):
            data = json.loads(response._text)
            data["meta"]["totalItemCount"] += 1
            response._text = json.dumps(data)
        return response

    env.server._charges = broken  # type: ignore[method-assign]
    return state


def _window_requests(env: Env, month: str) -> int:
    start = month_bounds_utc(month, CPH)[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    return sum(
        1 for _m, path, p in env.server.requests
        if path == "/charges" and p.get("fromDate") == start and p.get("perPage") == 100
    )


async def _run_for(env: Env, *, minutes: int, step_seconds: int = 31) -> None:
    for _ in range(minutes * 60 // step_seconds):
        env.clock.advance(seconds=step_seconds)
        await env.drain()


async def test_failed_import_window_backs_off_and_import_moves_on(env: Env) -> None:
    _history(env.server, utc(2026, 8, 1), 4, 3)  # Aug-Nov, 3 charges each
    _break_window(env, "2026-10")
    await env.drain()
    await _run_for(env, minutes=60)
    # One failed job (5 inconsistent passes), then a pause of 1 hour instead
    # of a new job every 30 seconds.
    assert _window_requests(env, "2026-10") == 5
    await _run_for(env, minutes=200)
    # After three failed jobs (1 h and 2 h pauses) the import moved on.
    meta = await env.meta()
    assert meta["import_state"] == "complete"
    assert meta["import_skipped_windows"] == ["2026-10"]
    assert await env.count() == 9  # Aug, Sep and Nov; nothing invented for October
    windows = await run_blocking(env.archive.windows)
    assert "2026-10" not in windows or not windows["2026-10"].verified_closed
    progress = await env.engine.async_progress()
    assert progress.import_skipped_windows == ("2026-10",)
    # 3 import jobs + at most one gap-repair job (24 h cooldown afterwards).
    assert _window_requests(env, "2026-10") <= 20


async def test_full_check_with_failed_month_is_not_reported_complete(env: Env) -> None:
    _history(env.server, utc(2026, 8, 1), 4, 3)
    await env.drain()
    state = _break_window(env, "2026-09")
    assert await env.engine.async_request_full_check()
    await _run_for(env, minutes=10)
    meta = await env.meta()
    assert meta.get("full_check_run_id") is None
    assert meta.get(META_FULL_LAST) is None
    progress = await env.engine.async_progress()
    assert progress.full_check_failed_windows == ("2026-09",)
    assert progress.full_check_retry_at is not None
    assert progress.full_check_retry_at - env.clock() <= timedelta(days=1)
    # Not repeated before the retry time ...
    env.server.requests.clear()
    await _run_for(env, minutes=60, step_seconds=600)
    assert _window_requests(env, "2026-08") == 0
    # ... but the next day, and then it completes.
    state["broken"] = False
    env.clock.advance(days=1)
    await env.drain()
    meta = await env.meta()
    assert meta.get(META_FULL_LAST) is not None
    progress = await env.engine.async_progress()
    assert progress.full_check_failed_windows == ()
    assert progress.full_check_retry_at is None


async def test_full_check_request_while_running_is_reported(env: Env) -> None:
    _history(env.server, utc(2026, 8, 1), 3, 2)
    await env.drain()
    assert await env.engine.async_request_full_check()
    await env.engine._step()  # starts the run and checks the first month
    assert (await env.engine.async_progress()).full_check_running
    assert not await env.engine.async_request_full_check()
    assert not (await env.engine.async_progress()).full_check_requested
    await env.drain()
    assert not (await env.engine.async_progress()).full_check_running


async def test_open_session_errors_back_off_and_keep_the_check_schedule(env: Env) -> None:
    created = utc(2026, 7, 10, 8)
    env.server.add(make_charge(77, created_at=created, started_at=created, stopped_at=None,
                               kwh="3.1", price=None, state="charging"))
    await env.drain()
    before = await run_blocking(env.archive.get_charge, 77)
    env.clock.advance(hours=2)
    env.server.inject("/charges/77", exception=connection_error(), times=4)
    await env.drain()
    env.server.requests.clear()
    # 4 failures: next tries after 30 min, 1 h, 2 h, 4 h (not every 30 min).
    for _ in range(8 * 12):
        env.clock.advance(minutes=5)
        await env.drain()
    attempts = env.server.count("/charges/77")
    assert attempts == 4
    stored = await run_blocking(env.archive.get_charge, 77)
    # Failed attempts do not advance the session's check schedule (which
    # would otherwise jump to the 14-day interval after an outage).
    assert stored.open_checks == before.open_checks + 1


def _corrupt_pages(env: Env, match: Any) -> dict[str, bool]:
    """Make every page whose request parameters match inconsistent."""
    original = env.server._charges
    state = {"broken": True}

    def broken(params: dict[str, Any]):  # type: ignore[no-untyped-def]
        response = original(params)
        if state["broken"] and match(params):
            data = json.loads(response._text)
            data["meta"]["currentPage"] += 7
            response._text = json.dumps(data)
        return response

    env.server._charges = broken  # type: ignore[method-assign]
    return state


FLOOR = "2015-01-01T00:00:00Z"


def _counter_requests(env: Env) -> int:
    """Discovery and probe requests (one item per page from the import floor)."""
    return sum(
        1 for _m, path, p in env.server.requests
        if path == "/charges" and p.get("fromDate") == FLOOR and p.get("perPage") == 1
    )


async def test_failed_discovery_backs_off(env: Env) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 2)
    state = _corrupt_pages(env, lambda p: p.get("fromDate") == FLOOR)
    await env.drain()
    await _run_for(env, minutes=50)
    one_job = _counter_requests(env)
    assert one_job >= 2  # the attempts of one failed job
    # The next job waits an hour after the failure, not 30 seconds.
    await _run_for(env, minutes=50)
    assert _counter_requests(env) == 2 * one_job
    assert (await env.meta()).get(META_IMPORT_STATE) in (None, "pending")
    state["broken"] = False
    await _run_for(env, minutes=180, step_seconds=300)
    assert (await env.meta())[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert await env.count() == 4


async def test_failed_probe_backs_off(env: Env) -> None:
    _history(env.server, utc(2026, 11, 1), 1, 2)
    env.server.add(make_charge(500, created_at=utc(2024, 3, 3, 8), started_at=utc(2024, 3, 3, 8),
                               stopped_at=utc(2024, 3, 3, 9)))
    assert await env.engine._step()  # discovery
    assert (await env.meta())[META_IMPORT_STATE] == "running"
    # Discovery is done: from now on only the probe asks from the import floor.
    state = _corrupt_pages(env, lambda p: p.get("fromDate") == FLOOR)
    env.server.requests.clear()
    await env.drain()
    await _run_for(env, minutes=50)
    one_job = _counter_requests(env)
    assert one_job >= 2
    await _run_for(env, minutes=50)
    assert _counter_requests(env) == 2 * one_job
    state["broken"] = False
    await _run_for(env, minutes=180, step_seconds=300)
    assert (await env.meta())[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert await env.count() == 3  # the older session behind 12 empty months


@pytest.mark.parametrize("month", ["2026-09", "2026-10"])
async def test_skipped_import_month_is_cleared_once_repaired(env: Env, month: str) -> None:
    _history(env.server, utc(2026, 8, 1), 4, 3)
    state = _break_window(env, month)
    await env.drain()
    await _run_for(env, minutes=260)
    assert (await env.meta())["import_skipped_windows"] == [month]
    # The server is consistent again. Gap repair (after its cooldown) reads
    # older months; the previous month is read by the rolling sync.
    state["broken"] = False
    await env.engine.async_rolling_sync()
    for _ in range(2):
        env.clock.advance(hours=25)
        await env.drain()
    windows = await run_blocking(env.archive.windows)
    assert windows[month].verified_closed
    assert await env.count() == 12
    # Once read, the month is no longer reported as skipped.
    assert (await env.engine.async_progress()).import_skipped_windows == ()
    assert "import_skipped_windows" not in await env.meta()


async def test_cleanup_keeps_the_jobs_of_a_running_full_check(env: Env) -> None:
    await env.drain()
    start = env.clock()
    for run_id, month in (("old-run", "2026-08"), ("running", "2026-09")):
        job_id = await run_blocking(
            lambda run_id=run_id, month=month: env.archive.create_job(
                KIND_FULL_CHECK, start, window_key=month, run_id=run_id
            )
        )
        await run_blocking(
            lambda job_id=job_id: env.archive.finish_job(job_id, start, status="failed")
        )
    await run_blocking(env.archive.set_meta, {META_FULL_RUN: "running"})
    # E.g. Home Assistant was off for a long time during the run.
    env.clock.advance(days=40)
    await env.engine._cleanup(env.clock())
    assert await run_blocking(env.archive.failed_jobs_in_run, "running") == ["2026-09"]
    assert await run_blocking(env.archive.failed_jobs_in_run, "old-run") == []


async def test_open_session_429_and_403_keep_the_check_schedule(env: Env) -> None:
    created = utc(2026, 7, 10, 8)
    env.server.add(make_charge(77, created_at=created, started_at=created, stopped_at=None,
                               kwh="3.1", price=None, state="charging"))
    await env.drain()
    before = await run_blocking(env.archive.get_charge, 77)
    env.clock.advance(hours=2)
    env.server.inject("/charges/77", status=429, body={"message": "slow"},
                      headers={"Retry-After": "120"})
    env.server.inject("/charges/77", status=403, body={"errorCode": "ACCESS_FORBIDDEN"})
    await env.drain()  # 429
    stored = await run_blocking(env.archive.get_charge, 77)
    assert stored.open_checks == before.open_checks
    env.clock.advance(seconds=121)
    await env.drain()  # 403: an API error for this one session, not a login problem
    stored = await run_blocking(env.archive.get_charge, 77)
    assert stored.open_checks == before.open_checks
    assert env.auth_failures == 0
    assert not env.engine.status.auth_failed
    env.server.requests.clear()
    env.clock.advance(minutes=20)
    await env.drain()
    assert env.server.count("/charges/77") == 0  # backing off
    env.clock.advance(minutes=15)
    await env.drain()
    assert env.server.count("/charges/77") == 1
    stored = await run_blocking(env.archive.get_charge, 77)
    assert stored.open_checks == before.open_checks + 1


async def test_old_finished_jobs_are_cleaned_up(env: Env) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 2)
    await env.drain()
    counts = await run_blocking(env.archive.job_counts)
    assert counts["import"]["done"] >= 1
    env.clock.advance(days=31)
    await env.drain()
    counts = await run_blocking(env.archive.job_counts)
    assert "import" not in counts and "discovery" not in counts
    assert counts["full_check"]["done"] >= 1  # recent jobs are kept


# ---------------------------------------------------------------------------
# Old open sessions, missing records, full check
# ---------------------------------------------------------------------------


async def test_old_open_session_is_checked_individually(env: Env) -> None:
    created = utc(2026, 7, 10, 8)
    env.server.add(make_charge(77, created_at=created, started_at=created, stopped_at=None,
                               kwh="3.1", price=None, state="charging"))
    env.server.add(make_charge(78, created_at=created + timedelta(hours=1)))
    await env.drain()
    stored = await run_blocking(env.archive.get_charge, 77)
    assert stored.record.state == "charging"
    # Later the session finished.
    env.server.add(make_charge(77, created_at=created, started_at=created,
                               stopped_at=created + timedelta(hours=5), kwh="30.2", price="105.70",
                               updated_at=utc(2026, 11, 20, 13)))
    env.server.requests.clear()
    env.clock.advance(hours=2)
    await env.drain()
    single = [path for m, path, p in env.server.requests if path == "/charges/77"]
    assert single == ["/charges/77"]
    stored = await run_blocking(env.archive.get_charge, 77)
    assert stored.record.state == "completed"
    assert str(stored.record.consumed_kwh) == "30.2"


async def test_open_session_404_is_flagged_not_deleted(env: Env) -> None:
    created = utc(2026, 6, 10, 8)
    env.server.add(make_charge(88, created_at=created, started_at=created, stopped_at=None,
                               state="charging"))
    await env.drain()
    del env.server.charges[88]
    env.clock.advance(hours=2)
    await env.drain()
    stored = await run_blocking(env.archive.get_charge, 88)
    assert stored is not None and stored.missing_since is not None


async def test_full_check_runs_as_month_jobs(env: Env) -> None:
    _history(env.server, utc(2026, 6, 1), 6, 3)
    await env.drain()
    env.server.requests.clear()
    await env.engine.async_request_full_check()
    progress = await env.engine.async_progress()
    assert progress.full_check_requested
    await env.drain()
    windows = [p["fromDate"] for m, path, p in env.server.requests
               if path == "/charges" and p["perPage"] == 100]
    expected = {
        month_bounds_utc(month, CPH)[0].strftime("%Y-%m-%dT%H:%M:%SZ")
        for month in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11")
    }
    # One short job (one request here) per month, each with its own fixed window.
    assert set(windows) == expected
    assert len(windows) == len(expected)
    meta = await env.meta()
    assert meta.get(META_FULL_LAST) is not None
    assert meta.get("full_check_run_id") is None
    progress = await env.engine.async_progress()
    assert progress.full_check_running is False
    jobs = await run_blocking(env.archive.active_jobs, KIND_FULL_CHECK)
    assert jobs == []


async def test_full_check_flags_deleted_records_but_keeps_them(env: Env) -> None:
    _history(env.server, utc(2026, 8, 1), 2, 3)
    await env.drain()
    removed = next(iter(env.server.charges))
    del env.server.charges[removed]
    await env.engine.async_request_full_check()
    await env.drain()
    stored = await run_blocking(env.archive.get_charge, removed)
    assert stored is not None and stored.missing_since is not None
    assert await env.count() == 6


async def test_full_check_due_after_interval(env: Env) -> None:
    _history(env.server, utc(2026, 10, 1), 1, 2)
    await env.drain()
    env.clock.advance(days=31)
    env.server.requests.clear()
    await env.drain()
    # Each month of the history is checked again, one window per job.
    months = {p["fromDate"] for m, path, p in env.server.requests
              if path == "/charges" and p["perPage"] == 100}
    assert month_bounds_utc("2026-10", CPH)[0].strftime("%Y-%m-%dT%H:%M:%SZ") in months


# ---------------------------------------------------------------------------
# Charges without a usable id
# ---------------------------------------------------------------------------


def _unreadable(created: datetime, charge_id: Any = "²") -> dict[str, Any]:
    """A charge whose id is not a usable number (e.g. a superscript digit)."""
    payload = make_charge(
        990, created_at=created, started_at=created,
        stopped_at=created + timedelta(hours=2), kwh="7", price="24.50",
    )
    payload["id"] = charge_id
    return payload


async def _month_issues(env: Env) -> tuple[list[str], list[str]]:
    snapshot = await run_blocking(
        lambda: build_snapshot(env.archive, CPH, env.clock(), timedelta(hours=6))
    )
    return snapshot.current.issues, snapshot.previous.issues


async def test_unreadable_charge_is_counted_and_flags_its_months(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 3)  # October and November
    await env.engine.async_rolling_sync()
    env.server.charges["bad"] = _unreadable(utc(2026, 11, 19, 7, 30))
    del env.server.charges[1]  # a stored October charge disappears at the same time
    for _ in range(2):
        env.clock.advance(minutes=15)
        stats = await env.engine.async_rolling_sync()  # not an inconsistent window
    assert stats.invalid == 1
    assert env.engine.status.last_error is None
    assert await env.count() == 6
    windows = await run_blocking(env.archive.windows)
    assert (windows["2026-10"].unreadable_items, windows["2026-11"].unreadable_items) == (0, 1)
    # With an unreadable charge in the pass, absence cannot be concluded.
    stored = await run_blocking(env.archive.get_charge, 1)
    assert stored is not None and stored.missing_since is None
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS in current
    assert ISSUE_UNREADABLE_ITEMS not in previous
    warnings = [r for r in caplog.records if "without a usable id" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING

    # Monta fixes the id: the charge is stored and the flag disappears.
    env.server.charges["bad"]["id"] = 990
    env.clock.advance(minutes=15)
    await env.engine.async_rolling_sync()
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-11"].unreadable_items == 0
    assert await run_blocking(env.archive.get_charge, 990) is not None
    stored = await run_blocking(env.archive.get_charge, 1)
    assert stored is not None and stored.missing_since is not None
    current, _previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS not in current


async def test_unreadable_charge_without_creation_time_flags_both_months(env: Env) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 3)
    bad = _unreadable(utc(2026, 11, 19, 7, 30), charge_id=None)
    env.server.charges["bad"] = bad
    original = env.server._charges

    def without_created(params: dict[str, Any]):  # type: ignore[no-untyped-def]
        response = original(params)
        data = json.loads(response._text)
        for item in data["data"]:
            if item["id"] is None:
                item["createdAt"] = None
        response._text = json.dumps(data)
        return response

    env.server._charges = without_created  # type: ignore[method-assign]
    await env.engine.async_rolling_sync()
    windows = await run_blocking(env.archive.windows)
    assert (windows["2026-10"].unreadable_items, windows["2026-11"].unreadable_items) == (1, 1)
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS in current and ISSUE_UNREADABLE_ITEMS in previous


async def test_unreadable_charge_does_not_block_the_import_of_its_month(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _history(env.server, utc(2026, 8, 1), 4, 3)  # August to November
    env.server.charges["bad"] = _unreadable(utc(2026, 9, 10, 7, 30))
    caplog.set_level(logging.INFO, logger="custom_components.norlys_public_charging.sync")
    await env.drain()
    await _run_for(env, minutes=30)
    meta = await env.meta()
    assert meta[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert "import_skipped_windows" not in meta
    # The unreadable charge may account for the rest of Monta's total: one
    # probe confirms that nothing older exists, so the import ends at the real
    # oldest month instead of walking a year of empty months.
    assert meta["import_oldest_window"] == "2026-08"
    assert meta["import_windows_done"] == 4
    assert meta["import_unreadable"] == 1
    assert _counter_requests(env) == 2  # discovery and that one probe
    assert "History import complete (Monta has no charges created before 2026-08)" in caplog.text
    assert await env.count() == 12  # the other September charges are stored
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-09"].unreadable_items == 1
    assert windows["2026-09"].verified_closed
    assert windows["2026-08"].unreadable_items == 0

    def issues(month: str) -> list[str]:
        return month_detail(
            env.archive, month, tz=CPH, now=env.clock(), stale_after=timedelta(hours=6),
            offset=0, limit=50,
        )["month"]["issues"]

    september, october, august = await asyncio.gather(
        run_blocking(lambda: issues("2026-09")),
        run_blocking(lambda: issues("2026-10")),
        run_blocking(lambda: issues("2026-08")),
    )
    assert ISSUE_UNREADABLE_ITEMS in september
    assert ISSUE_UNREADABLE_ITEMS in october  # it may have stopped in October
    assert ISSUE_UNREADABLE_ITEMS not in august


async def test_full_check_with_an_unreadable_charge_marks_nothing_missing(env: Env) -> None:
    _history(env.server, utc(2026, 8, 1), 4, 3)  # ids 1-3 are created in August
    await env.drain()
    env.server.charges["bad"] = _unreadable(utc(2026, 8, 10, 7, 30))
    del env.server.charges[2]
    assert await env.engine.async_request_full_check()
    await env.drain()
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-08"].unreadable_items == 1
    stored = await run_blocking(env.archive.get_charge, 2)
    # Charge 2 may be the unreadable one: it is not marked as missing.
    assert stored is not None and stored.missing_since is None
    # Without the unreadable charge, the next full check concludes absence.
    del env.server.charges["bad"]
    env.clock.advance(days=31)
    assert await env.engine.async_request_full_check()
    await env.drain()
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-08"].unreadable_items == 0
    stored = await run_blocking(env.archive.get_charge, 2)
    assert stored is not None and stored.missing_since is not None


async def test_unreadable_session_flags_every_month_until_it_stops(env: Env) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 3)
    created = utc(2026, 10, 30, 8)
    bad = make_charge(
        990, created_at=created, started_at=created, stopped_at=None, kwh=None, price=None,
        state="charging",
    )
    bad["id"] = "²"
    env.server.charges["bad"] = bad
    await env.drain()
    await env.engine.async_rolling_sync()
    october = (await run_blocking(env.archive.windows))["2026-10"]
    assert (october.unreadable_items, october.unreadable_until) == (1, "open")

    # In December the session stops on 1 December. The rolling sync no longer
    # reads October, but December is still flagged: the charge was open.
    env.clock.advance(days=12)
    bad.update(state="completed", stoppedAt="2026-12-01T09:00:00Z", consumedKwh=300)
    await env.engine.async_rolling_sync()
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS in current and ISSUE_UNREADABLE_ITEMS in previous

    # A full check reads October again and learns when the charge stopped.
    assert await env.engine.async_request_full_check()
    await env.drain()
    october = (await run_blocking(env.archive.windows))["2026-10"]
    assert october.unreadable_until == "2026-12-01T09:00:00.000000+00:00"
    env.clock.advance(days=35)  # January 2027
    await env.engine.async_rolling_sync()
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS not in current  # January
    assert ISSUE_UNREADABLE_ITEMS in previous  # December, where it is billed


def _without_created_at_for_null_ids(env: Env) -> None:
    """Monta returns charges whose id is null without a creation time as well."""
    original = env.server._charges

    def without_created(params: dict[str, Any]):  # type: ignore[no-untyped-def]
        response = original(params)
        data = json.loads(response._text)
        for item in data["data"]:
            if item["id"] is None:
                item["createdAt"] = None
        response._text = json.dumps(data)
        return response

    env.server._charges = without_created  # type: ignore[method-assign]


@pytest.mark.parametrize("stored_first", [False, True])
async def test_import_does_not_stop_early_when_an_unreadable_charge_is_also_stored(
    env: Env, stored_first: bool
) -> None:
    _history(env.server, utc(2025, 11, 1), 1, 1, start_id=1)  # one charge a year earlier
    _history(env.server, utc(2026, 9, 1), 3, 3, start_id=10)  # September to November
    bad = _unreadable(utc(2026, 11, 10, 8), charge_id=990)
    env.server.charges[990] = bad
    if stored_first:
        # Stored by the rolling sync, then returned without a usable id.
        await env.engine.async_rolling_sync()
        bad["id"] = "x"
    else:
        # Counted as unreadable by the import, then fixed and stored.
        bad["id"] = "x"
    for _ in range(200):
        await env.engine._step()
        if (await env.meta()).get("import_windows_done", 0) >= 1:
            break
    if not stored_first:
        bad["id"] = 990
        env.clock.advance(minutes=15)
        await env.engine.async_rolling_sync()
    await env.drain()
    await _run_for(env, minutes=30)
    meta = await env.meta()
    # The charge is counted both as stored and as unreadable; that must not
    # end the import before November 2025.
    assert meta[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert meta["import_oldest_window"] == "2025-11"
    assert await run_blocking(env.archive.get_charge, 1) is not None
    assert await env.count() == 11
    # One probe after September (it finds the older charge); the empty months
    # before it cost no probe each.
    assert _counter_requests(env) == 2


async def test_unreadable_charge_billed_before_its_creation_month_flags_that_month(
    env: Env,
) -> None:
    # Offline charger: the session ran on 31 October (local time), and Monta
    # created the charge when the charger reported it after midnight.
    env.server.add(make_charge(1, created_at=utc(2026, 11, 5, 8), started_at=utc(2026, 11, 5, 8),
                               stopped_at=utc(2026, 11, 5, 9)))
    bad = make_charge(
        990, created_at=utc(2026, 10, 31, 23, 30), started_at=utc(2026, 10, 31, 19),
        stopped_at=utc(2026, 10, 31, 21), kwh="20", price="70",
    )
    bad["id"] = "²"
    env.server.charges["bad"] = bad
    await env.engine.async_rolling_sync()
    november = (await run_blocking(env.archive.windows))["2026-11"]
    assert november.unreadable_from == "2026-10-31T21:00:00.000000+00:00"
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS in previous  # October, where it would be billed
    assert ISSUE_UNREADABLE_ITEMS in current
    # A background pass over November (here the full check) keeps the time.
    assert await env.engine.async_request_full_check()
    await env.drain()
    november = (await run_blocking(env.archive.windows))["2026-11"]
    assert (november.unreadable_items, november.unreadable_from) == (
        1, "2026-10-31T21:00:00.000000+00:00"
    )
    assert ISSUE_UNREADABLE_ITEMS in (await _month_issues(env))[1]
    # October is listed in the history although no stored session lies there.
    months = await run_blocking(lambda: available_months(env.archive, CPH, env.clock()))
    assert months == ["2026-11", "2026-10"]


async def test_old_creation_month_with_an_open_unreadable_charge_is_read_again(
    env: Env,
) -> None:
    _history(env.server, utc(2026, 10, 1), 2, 3)
    created = utc(2026, 10, 30, 8)
    bad = make_charge(
        990, created_at=created, started_at=created, stopped_at=None, kwh=None, price=None,
        state="charging",
    )
    bad["id"] = "²"
    env.server.charges["bad"] = bad
    await env.drain()
    october = (await run_blocking(env.archive.windows))["2026-10"]
    assert (october.unreadable_items, october.unreadable_until) == (1, "open")

    # On 1 December the session stops, and Monta returns it with a usable id.
    env.clock.advance(days=12)
    bad.update(id=990, state="completed", stoppedAt="2026-12-01T09:00:00Z", consumedKwh=30)
    await env.engine.async_rolling_sync()
    assert ISSUE_UNREADABLE_ITEMS in (await _month_issues(env))[0]
    # The rolling sync no longer reads October, and no full check is due yet:
    # the daily re-read of the creation month picks the charge up.
    await env.drain()
    assert await run_blocking(env.archive.get_charge, 990) is not None
    october = (await run_blocking(env.archive.windows))["2026-10"]
    assert october.unreadable_items == 0
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS not in current and ISSUE_UNREADABLE_ITEMS not in previous
    assert META_FULL_LAST not in await env.meta()


async def test_unreadable_window_before_the_oldest_month_is_read_again(env: Env) -> None:
    # A new account: every charge is from November. Monta returns one without
    # id or creation time, so both October and November count it.
    env.server.add(make_charge(1, created_at=utc(2026, 11, 5, 8), started_at=utc(2026, 11, 5, 8),
                               stopped_at=utc(2026, 11, 5, 9)))
    bad = _unreadable(utc(2026, 11, 10, 8), charge_id=None)
    env.server.charges["bad"] = bad
    _without_created_at_for_null_ids(env)
    await env.engine.async_rolling_sync()
    await env.drain()
    meta = await env.meta()
    assert meta[META_IMPORT_STATE] == IMPORT_COMPLETE
    assert meta["import_oldest_window"] == "2026-11"
    assert (await run_blocking(env.archive.windows))["2026-10"].unreadable_items == 1

    # Monta fixes the charge. In December the rolling sync no longer reads
    # October, which lies before the import's oldest month.
    bad["id"] = 990
    env.clock.advance(days=15)
    await env.engine.async_rolling_sync()
    await env.drain()
    windows = await run_blocking(env.archive.windows)
    assert windows["2026-10"].unreadable_items == 0
    assert windows["2026-10"].unreadable_until is None
    current, previous = await _month_issues(env)
    assert ISSUE_UNREADABLE_ITEMS not in previous  # November
