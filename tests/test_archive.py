"""SQLite archive tests (blocking API, run outside the event loop)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
import logging
from pathlib import Path
import sqlite3
import time

import pytest

from custom_components.norlys_public_charging.archive import (
    KIND_IMPORT,
    PAGE_OK,
    SCHEMA_VERSION,
    Archive,
    ArchiveAccountMismatchError,
    ArchiveClosedError,
    ArchiveFrozenError,
    ArchiveVersionError,
    WindowSpec,
)
from custom_components.norlys_public_charging.billing import ISSUE_MISSING_STOP_TIME
from custom_components.norlys_public_charging.history import available_months, export_csv
from custom_components.norlys_public_charging.snapshot import build_snapshot

from .fake_monta import make_charge
from .helpers import CPH, utc

NOW = utc(2026, 11, 20, 12)


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    arc = Archive(tmp_path / "archive_test.sqlite3", "acct1")
    arc.open()
    yield arc
    arc.close()


def _charge(charge_id: int, **kwargs: object) -> dict:
    defaults = dict(
        created_at=utc(2026, 11, 5, 8),
        started_at=utc(2026, 11, 5, 8),
        stopped_at=utc(2026, 11, 5, 9),
        updated_at=utc(2026, 11, 5, 9),
    )
    defaults.update(kwargs)
    return make_charge(charge_id, **defaults)  # type: ignore[arg-type]


def test_insert_and_read(archive: Archive) -> None:
    stats = archive.commit_fetched([_charge(1, kwh="22.69", price="79.69")], NOW, NOW)
    assert stats.inserted == 1 and stats.changed
    stored = archive.get_charge(1)
    assert stored is not None
    assert stored.record.consumed_kwh == Decimal("22.69")
    assert stored.record.price == Decimal("79.69")
    assert stored.record.currency == "DKK"


def test_newer_update_wins_and_older_never_overwrites(archive: Archive) -> None:
    archive.commit_fetched([_charge(1, price="10.00", updated_at=utc(2026, 11, 5, 9))], NOW, NOW)
    # Price correction with a newer updatedAt is applied and recorded as revision.
    stats = archive.commit_fetched(
        [_charge(1, price="12.00", updated_at=utc(2026, 11, 6, 9))], NOW, NOW
    )
    assert stats.updated == 1
    assert archive.get_charge(1).record.price == Decimal("12.00")
    assert archive.revisions_for([1]) == {1: 1}
    # An older response (delayed page) must not overwrite the newer data.
    stats = archive.commit_fetched(
        [_charge(1, price="10.00", updated_at=utc(2026, 11, 5, 9))], NOW + timedelta(minutes=5),
        NOW + timedelta(minutes=5),
    )
    assert stats.stale == 1 and not stats.changed
    assert archive.get_charge(1).record.price == Decimal("12.00")
    # A response without updatedAt cannot prove it is newer.
    payload = _charge(1, price="9.00")
    payload["updatedAt"] = None
    archive.commit_fetched([payload], NOW + timedelta(hours=1), NOW + timedelta(hours=1))
    assert archive.get_charge(1).record.price == Decimal("12.00")


def test_identical_refetch_is_unchanged(archive: Archive) -> None:
    archive.commit_fetched([_charge(1)], NOW, NOW)
    stats = archive.commit_fetched([_charge(1)], NOW + timedelta(minutes=15), NOW)
    assert stats.unchanged == 1 and not stats.changed


def test_missing_from_api_is_flagged_never_deleted(archive: Archive) -> None:
    archive.commit_fetched([_charge(1), _charge(2, created_at=utc(2026, 11, 6, 8))], NOW, NOW)
    stats = archive.commit_fetched(
        [_charge(1)], NOW, NOW, verified_range=(utc(2026, 11, 1), NOW)
    )
    assert stats.missing_marked == 1
    stored = archive.get_charge(2)
    assert stored is not None and stored.missing_since is not None
    assert archive.counts()["total"] == 2
    # It comes back: the flag is cleared and counted as a change.
    stats = archive.commit_fetched(
        [_charge(1), _charge(2, created_at=utc(2026, 11, 6, 8))], NOW, NOW,
        verified_range=(utc(2026, 11, 1), NOW),
    )
    assert stats.missing_cleared == 1 and stats.changed
    assert archive.get_charge(2).missing_since is None


def test_older_fetched_data_does_not_clear_a_newer_missing_flag(archive: Archive) -> None:
    later = NOW + timedelta(minutes=30)
    archive.commit_fetched([_charge(1), _charge(2, created_at=utc(2026, 11, 6, 8))], NOW, NOW)
    # A rolling pass at ``later`` no longer sees charge 2.
    archive.commit_fetched([_charge(1)], later, later, verified_range=(utc(2026, 11, 1), later))
    assert archive.get_charge(2).missing_since == later
    # A slow job commits pages it fetched *before* that pass: the flag stays.
    stats = archive.commit_fetched(
        [_charge(2, created_at=utc(2026, 11, 6, 8))], NOW, later + timedelta(minutes=1)
    )
    assert stats.missing_cleared == 0
    assert archive.get_charge(2).missing_since == later
    # Seen again after the flag was set: cleared.
    stats = archive.commit_fetched(
        [_charge(2, created_at=utc(2026, 11, 6, 8))], later + timedelta(minutes=2),
        later + timedelta(minutes=2),
    )
    assert stats.missing_cleared == 1
    assert archive.get_charge(2).missing_since is None


def test_charges_outside_verified_range_are_not_flagged(archive: Archive) -> None:
    archive.commit_fetched([_charge(1, created_at=utc(2026, 9, 1, 8))], NOW, NOW)
    archive.commit_fetched([], NOW, NOW, verified_range=(utc(2026, 10, 1), NOW))
    assert archive.get_charge(1).missing_since is None


def test_month_attribution_by_stop_time(archive: Archive) -> None:
    archive.commit_fetched(
        [
            # Created in October, stopped 00:30 local time on 1 November.
            _charge(1, created_at=utc(2026, 10, 31, 22), started_at=utc(2026, 10, 31, 22),
                    stopped_at=utc(2026, 10, 31, 23, 30)),
            _charge(2, stopped_at=utc(2026, 11, 30, 22, 59)),
            _charge(3, stopped_at=utc(2026, 11, 30, 23, 0)),  # 00:00 local, December
        ],
        NOW,
        NOW,
    )
    november = archive.month_charges(utc(2026, 10, 31, 23), utc(2026, 11, 30, 23))
    assert sorted(c.record.charge_id for c in november) == [1, 2]


def test_windows_closed_only_when_fully_verified(archive: Archive) -> None:
    spec = WindowSpec("2026-11", utc(2026, 10, 31, 23), utc(2026, 11, 30, 23), fully_covered=True)
    archive.commit_fetched([], NOW, NOW, windows=[spec])
    assert archive.windows()["2026-11"].verified_closed is False  # month not over yet
    later = utc(2026, 12, 1, 0)
    archive.commit_fetched([], later, later, windows=[spec])
    assert archive.windows()["2026-11"].verified_closed is True


def test_coverage_override_is_audited(archive: Archive) -> None:
    archive.commit_fetched([_charge(1)], NOW, NOW)
    assert archive.set_coverage(1, False, "tredjepartslader", NOW)
    stored = archive.get_charge(1)
    assert stored.covered is False and stored.coverage_note == "tredjepartslader"
    assert archive.audit_entries()[0].kind == "session_coverage"
    assert archive.set_coverage(999, False, None, NOW) is False


def test_terms_periods_and_audit(archive: Archive) -> None:
    archive.add_terms(valid_from="2026-01", plan_name="Oplad Ude 15", included_kwh=Decimal(250),
                      subscription_dkk=Decimal(499), eligibility_confirmed=True, now=NOW)
    archive.add_terms(valid_from="2026-12", plan_name="Oplad Ude 25", included_kwh=Decimal(400),
                      subscription_dkk=Decimal(699), eligibility_confirmed=True, now=NOW)
    terms = archive.list_terms()
    assert [(t.valid_from, t.valid_to) for t in terms] == [("2026-01", "2026-11"), ("2026-12", None)]
    # Re-entering the same start month supersedes instead of duplicating.
    archive.add_terms(valid_from="2026-12", plan_name="Oplad Ude 25", included_kwh=Decimal(400),
                      subscription_dkk=Decimal(649), eligibility_confirmed=True, now=NOW)
    terms = archive.list_terms()
    assert len(terms) == 2 and terms[1].subscription_dkk == Decimal(649)
    # A period inserted before a later one ends before it.
    archive.add_terms(valid_from="2026-06", plan_name="Test", included_kwh=Decimal(100),
                      subscription_dkk=Decimal(1), eligibility_confirmed=False, now=NOW)
    terms = archive.list_terms()
    assert [(t.valid_from, t.valid_to) for t in terms] == [
        ("2026-01", "2026-05"), ("2026-06", "2026-11"), ("2026-12", None)
    ]
    kinds = {entry.kind for entry in archive.audit_entries(50)}
    assert {"terms_added", "terms_closed", "terms_superseded"} <= kinds
    with pytest.raises(ValueError):
        archive.add_terms(valid_from="2026-13", plan_name="x", included_kwh=Decimal(1),
                          subscription_dkk=Decimal(1), eligibility_confirmed=True, now=NOW)


def test_surcharges_and_month_extras(archive: Archive) -> None:
    archive.set_surcharge("2026-11", Decimal("1.35"), "published", "norlys.dk", NOW)
    archive.set_surcharge("2026-12", Decimal("1.10"), "budget", None, NOW)
    assert archive.list_surcharges()["2026-11"].rate_dkk_per_kwh == Decimal("1.35")
    assert archive.remove_surcharge("2026-12", NOW)
    assert "2026-12" not in archive.list_surcharges()
    archive.set_month_extras("2026-11", fees_dkk=Decimal("6.75"), invoiced_dkk=None,
                             invoice_confirmed=True, note=None, now=NOW)
    extras = archive.list_month_extras()["2026-11"]
    # A confirmation without an amount is not stored as confirmed.
    assert extras.invoice_confirmed is False


def test_reopen_and_account_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "a.sqlite3"
    arc = Archive(path, "acct1")
    arc.open()
    arc.commit_fetched([_charge(1)], NOW, NOW)
    arc.close()
    again = Archive(path, "acct1")
    again.open()
    assert again.get_charge(1) is not None
    again.close()
    other = Archive(path, "acct2")
    with pytest.raises(ArchiveAccountMismatchError):
        other.open()


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.sqlite3"
    arc = Archive(path, "acct1")
    arc.open()
    arc.close()
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    with pytest.raises(ArchiveVersionError):
        Archive(path, "acct1").open()


def test_migration_from_older_schema_keeps_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An upgrade copies the old file before running a newer migration."""
    from custom_components.norlys_public_charging import archive as archive_module

    path = tmp_path / "a.sqlite3"
    arc = Archive(path, "acct1")
    arc.open()
    arc.commit_fetched([_charge(1)], NOW, NOW)
    arc.close()
    migrations = dict(archive_module.MIGRATIONS)
    migrations[SCHEMA_VERSION + 1] = ("ALTER TABLE charges ADD COLUMN test_extra TEXT",)
    monkeypatch.setattr(archive_module, "MIGRATIONS", migrations)
    monkeypatch.setattr(archive_module, "SCHEMA_VERSION", SCHEMA_VERSION + 1)
    upgraded = Archive(path, "acct1")
    upgraded.open()
    assert upgraded.get_charge(1) is not None
    upgraded.close()
    assert (tmp_path / f"a.sqlite3.schema{SCHEMA_VERSION}.bak").exists()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1


def test_migration_to_the_current_schema_keeps_windows_and_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.norlys_public_charging import archive as archive_module

    path = tmp_path / "v1.sqlite3"
    with monkeypatch.context() as patched:
        patched.setattr(archive_module, "SCHEMA_VERSION", 1)
        arc = Archive(path, "acct1")
        arc.open()
        assert arc._conn is not None
        arc._conn.execute(
            "INSERT INTO windows (window_key, from_utc, to_utc, verified_at, verified_closed, "
            "item_count) VALUES ('2026-10', '2026-09-30T22:00:00+00:00', "
            "'2026-10-31T23:00:00+00:00', '2026-11-02T00:00:00+00:00', 1, 3)"
        )
        arc._conn.execute(
            "INSERT INTO energy_surcharges (month, rate_dkk_per_kwh, status, source, "
            "updated_at) VALUES ('2026-10', '0.62', 'published', NULL, "
            "'2026-11-02T00:00:00+00:00')"
        )
        arc.close()
    upgraded = Archive(path, "acct1")
    upgraded.open()
    assert upgraded.schema_version() == SCHEMA_VERSION == 4
    # Every rate from before the import existed was entered by the user.
    surcharge = upgraded.list_surcharges()["2026-10"]
    assert surcharge.origin == "manual" and surcharge.rate_dkk_per_kwh == Decimal("0.62")
    window = upgraded.windows()["2026-10"]
    assert window.verified_closed and window.item_count == 3 and window.unreadable_items == 0
    assert window.unreadable_until is None and window.unreadable_from is None
    job_id = upgraded.create_job(KIND_IMPORT, NOW, window_key="2026-09")
    job = upgraded.get_job(job_id)
    assert job is not None and job.unreadable_items == 0 and job.unreadable_from is None
    upgraded.close()
    assert (tmp_path / "v1.sqlite3.schema1.bak").exists()


@pytest.mark.parametrize("had_until", [False, True])
def test_development_schema_2_archives_are_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, had_until: bool
) -> None:
    """Schema 2 existed in two development forms: with and without unreadable_until."""
    from custom_components.norlys_public_charging import archive as archive_module

    path = tmp_path / "v2.sqlite3"
    with monkeypatch.context() as patched:
        patched.setattr(archive_module, "SCHEMA_VERSION", 2)
        arc = Archive(path, "acct1")
        arc.open()
        assert arc._conn is not None
        columns, values = "", ""
        if had_until:
            arc._conn.execute("ALTER TABLE windows ADD COLUMN unreadable_until TEXT")
            arc._conn.execute("ALTER TABLE jobs ADD COLUMN unreadable_until TEXT")
            columns, values = ", unreadable_until", ", 'open'"
        arc._conn.execute(
            "INSERT INTO windows (window_key, from_utc, to_utc, verified_at, verified_closed, "
            f"item_count, unreadable_items{columns}) VALUES ('2026-10', "
            "'2026-09-30T22:00:00+00:00', '2026-10-31T23:00:00+00:00', "
            f"'2026-11-02T00:00:00+00:00', 1, 3, 1{values})"
        )
        # A running import job with a staged page holding an unreadable charge,
        # and a finished one.
        for status, next_page in (("running", 1), ("done", 2)):
            arc._conn.execute(
                "INSERT INTO jobs (kind, window_key, status, next_page, expected_total, "
                f"expected_pages, per_page, created_at, updated_at, unreadable_items{columns}) "
                f"VALUES ('import', '2026-09', '{status}', {next_page}, 150, 2, 100, "
                f"'2026-11-02T00:00:00+00:00', '2026-11-02T00:00:00+00:00', 1{values})"
            )
        arc._conn.execute(
            "INSERT INTO job_items (job_id, charge_id, page, raw_json, fetched_at) "
            "VALUES (1, 5, 0, '{}', '2026-11-02T00:00:00+00:00')"
        )
        arc.close()
    upgraded = Archive(path, "acct1")
    upgraded.open()
    assert upgraded.schema_version() == SCHEMA_VERSION
    window = upgraded.windows()["2026-10"]
    assert window.unreadable_items == 1
    # The stored count's times are unknown: still open, and read again soon.
    assert window.unreadable_until == "open"
    assert window.unreadable_from is None
    assert window.verified_at is None and window.verified_closed
    running, done = upgraded.get_job(1), upgraded.get_job(2)
    assert running is not None and done is not None
    assert (running.next_page, running.unreadable_items, running.expected_total) == (0, 0, None)
    assert (running.unreadable_until, running.unreadable_from) == (None, None)
    assert (done.next_page, done.unreadable_items) == (2, 1)
    assert upgraded._conn is not None
    assert upgraded._conn.execute("SELECT COUNT(*) FROM job_items").fetchone()[0] == 0
    spec = WindowSpec("2026-11", utc(2026, 10, 31, 23), utc(2026, 11, 30, 23), True,
                      unreadable_items=1, unreadable_until="open",
                      unreadable_from="2026-11-03T08:00:00.000000+00:00")
    upgraded.commit_fetched([], NOW, NOW, windows=[spec])
    assert upgraded.windows()["2026-11"].unreadable_from == "2026-11-03T08:00:00.000000+00:00"
    job_id = upgraded.create_job(KIND_IMPORT, NOW, window_key="2026-08")
    assert upgraded.get_job(job_id) is not None
    upgraded.close()
    assert (tmp_path / "v2.sqlite3.schema2.bak").exists()


def test_unreadable_items_count_toward_the_page_and_reset_on_restart(archive: Archive) -> None:
    start, end = utc(2026, 8, 31, 22), utc(2026, 9, 30, 22)
    job_id = archive.create_job(KIND_IMPORT, NOW, window_key="2026-09", from_utc=start, to_utc=end)
    bad = _charge(2, created_at=utc(2026, 9, 10, 8))
    bad["id"] = "①"
    outcome = archive.stage_page_checked(
        job_id, 0, total_items=2, total_pages=1, per_page=100,
        payloads=[_charge(1, created_at=utc(2026, 9, 10, 7)), bad], fetched_at=NOW, now=NOW,
    )
    assert outcome.status == PAGE_OK and outcome.done and outcome.staged_total == 2
    job = archive.get_job(job_id)
    assert job is not None and job.unreadable_items == 1
    assert job.unreadable_until is not None and job.unreadable_from is not None
    # A restart discards the staged pages, the count and times included.
    assert archive.restart_job(job_id, "test", NOW, max_attempts=5)
    job = archive.get_job(job_id)
    assert job is not None and job.unreadable_items == 0
    assert job.unreadable_until is None and job.unreadable_from is None


def test_a_partial_pass_does_not_clear_the_unreadable_count(archive: Archive) -> None:
    november = (utc(2026, 10, 31, 23), utc(2026, 11, 30, 23))
    after = utc(2026, 12, 5, 12)

    def commit(now: datetime, unreadable: int, **kwargs: object) -> int:
        spec = WindowSpec(
            "2026-11", *november, unreadable_items=unreadable,
            unreadable_until="open" if unreadable else None, **kwargs,  # type: ignore[arg-type]
        )
        stats = archive.commit_fetched([], now, now, windows=[spec])
        assert stats.unreadable_windows["2026-11"] == archive.windows()["2026-11"].unreadable_items
        return stats.unreadable_windows["2026-11"]

    assert commit(after, 1, fully_covered=True) == 1
    # A delayed job that only covered November up to the evening of the 30th.
    assert commit(after, 0, fully_covered=False, covered_to=utc(2026, 11, 30, 21)) == 1
    assert archive.windows()["2026-11"].unreadable_until == "open"
    # A rolling pass over the running month reaches the commit time: it decides.
    assert commit(NOW, 0, fully_covered=False, covered_to=NOW) == 0
    assert commit(after, 1, fully_covered=True) == 1
    # A pass over the whole month decides as well.
    assert commit(after, 0, fully_covered=True) == 0
    assert archive.windows()["2026-11"].unreadable_until is None


def test_a_partial_pass_keeps_the_earliest_billing_time(archive: Archive) -> None:
    november = (utc(2026, 10, 31, 23), utc(2026, 11, 30, 23))
    after = utc(2026, 12, 5, 12)
    early, late = "2026-10-31T21:00:00.000000+00:00", "2026-11-20T09:00:00.000000+00:00"

    def commit(first: str, *, fully_covered: bool) -> str | None:
        spec = WindowSpec("2026-11", *november, fully_covered, unreadable_items=1,
                          unreadable_until=late, unreadable_from=first,
                          covered_to=None if fully_covered else utc(2026, 11, 30, 21))
        archive.commit_fetched([], after, after, windows=[spec])
        return archive.windows()["2026-11"].unreadable_from

    assert commit(early, fully_covered=True) == early
    assert commit(late, fully_covered=False) == early  # a partial pass may have missed it
    assert commit(late, fully_covered=True) == late  # a whole pass decides


def test_closed_archive_raises(tmp_path: Path) -> None:
    arc = Archive(tmp_path / "a.sqlite3", "acct1")
    arc.open()
    arc.close()
    with pytest.raises(ArchiveClosedError):
        arc.get_charge(1)


async def test_archive_refuses_event_loop_calls(tmp_path: Path) -> None:
    """Blocking database work must never run in the event loop."""
    arc = Archive(tmp_path / "a.sqlite3", "acct1")
    with pytest.raises(RuntimeError, match="event loop"):
        arc.open()
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, arc.open)
    with pytest.raises(RuntimeError, match="event loop"):
        arc.counts()
    await loop.run_in_executor(None, arc.close)


def test_freeze_blocks_writes_until_thaw(archive: Archive) -> None:
    import threading

    archive.freeze_writes()
    done = threading.Event()

    def writer() -> None:
        archive.commit_fetched([_charge(1)], NOW, NOW)
        done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    assert not done.wait(0.3)
    assert archive.get_charge(1) is None  # reads still work
    archive.thaw_writes()
    assert done.wait(5)
    thread.join()
    assert archive.get_charge(1) is not None


def test_frozen_writes_wait_while_the_backup_still_runs(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import threading

    from custom_components.norlys_public_charging import archive as archive_module

    monkeypatch.setattr(archive_module, "FREEZE_MAX_SECONDS", 0.05)
    monkeypatch.setattr(archive_module, "FREEZE_POLL_SECONDS", 0.05)
    running = threading.Event()
    running.set()
    archive.freeze_writes(still_frozen=running.is_set)
    done = threading.Event()

    def writer() -> None:
        archive.commit_fetched([_charge(1)], NOW, NOW)
        done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    # Far beyond the safety limit, but the backup is still reported as running.
    assert not done.wait(0.5)
    # The longer wait is logged as a warning, once.
    warnings = [
        r for r in caplog.records
        if "they resume when it ends" in r.getMessage() and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    running.clear()  # its end was never reported: writes resume on their own
    assert done.wait(5)
    thread.join()
    assert archive.get_charge(1) is not None
    assert "frozen for too long" in caplog.text


def test_frozen_writes_resume_after_the_absolute_limit(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import threading

    from custom_components.norlys_public_charging import archive as archive_module

    monkeypatch.setattr(archive_module, "FREEZE_MAX_SECONDS", 0.05)
    monkeypatch.setattr(archive_module, "FREEZE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(archive_module, "FREEZE_ABSOLUTE_MAX_SECONDS", 0.4)
    # The backup manager reports a backup that never ends (e.g. Supervisor
    # lost the job).
    archive.freeze_writes(still_frozen=lambda: True)
    done = threading.Event()

    def writer() -> None:
        archive.commit_fetched([_charge(1)], NOW, NOW)
        done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    assert not done.wait(0.2)
    assert done.wait(5)
    thread.join()
    assert archive.get_charge(1) is not None
    assert "for a backup that has not ended; resuming" in caplog.text


def test_a_writer_does_not_resume_a_new_freeze_early(
    archive: Archive, monkeypatch: pytest.MonkeyPatch
) -> None:

    from custom_components.norlys_public_charging import archive as archive_module

    monkeypatch.setattr(archive_module, "FREEZE_MAX_SECONDS", 30)
    archive.freeze_writes()  # no backup manager to ask
    # A writer whose wait ran out because it read the start of an earlier
    # freeze: the new freeze has just started, so it keeps waiting.
    deadline = archive._keep_frozen_until()
    assert deadline is not None
    assert deadline - time.monotonic() > 20
    assert not archive._writes_allowed.is_set()
    archive.thaw_writes()
    assert archive._keep_frozen_until() is None


def test_a_new_backup_during_the_resume_check_keeps_writes_paused(
    archive: Archive, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import threading

    from custom_components.norlys_public_charging import archive as archive_module

    monkeypatch.setattr(archive_module, "FREEZE_MAX_SECONDS", 0.05)
    monkeypatch.setattr(archive_module, "FREEZE_POLL_SECONDS", 0.05)
    second_backup = threading.Event()

    def first_backup_still_running() -> bool:
        # The first backup's end was never reported and the backup manager is
        # idle, so writes are about to resume. Exactly now a new backup starts.
        if not second_backup.is_set():
            second_backup.set()
            thread = threading.Thread(target=archive.freeze_writes, args=(lambda: True,))
            thread.start()
            thread.join()
        return False

    archive.freeze_writes(still_frozen=first_backup_still_running)
    done = threading.Event()

    def writer() -> None:
        archive.commit_fetched([_charge(1)], NOW, NOW)
        done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    assert second_backup.wait(5)
    # The new backup's freeze holds: the writer does not resume it.
    assert not done.wait(0.5)
    assert not archive._writes_allowed.is_set()
    assert "resuming" not in caplog.text
    archive.thaw_writes()  # the new backup ends normally
    assert done.wait(5)
    thread.join()
    assert archive.get_charge(1) is not None


def test_hourly_totals_skip_unknown_energy(archive: Archive) -> None:
    archive.commit_fetched(
        [
            _charge(1, stopped_at=utc(2026, 11, 5, 9, 10), kwh="10", price="30"),
            _charge(2, stopped_at=utc(2026, 11, 5, 9, 50), kwh="5", price="15"),
            _charge(3, stopped_at=utc(2026, 11, 5, 10, 5), kwh=None, price="15"),
            _charge(4, stopped_at=utc(2026, 11, 5, 11, 5), kwh="2", price="1", currency="EUR"),
        ],
        NOW,
        NOW,
    )
    totals = archive.hourly_totals()
    assert totals[0][1:] == (Decimal(15), Decimal(45))
    assert len(totals) == 2
    assert totals[1][1:] == (Decimal(2), Decimal(0))


def test_archive_is_not_opened_while_writes_are_paused(tmp_path: Path) -> None:
    arc = Archive(tmp_path / "archive_frozen.sqlite3", "acct1")
    arc.freeze_writes()  # a backup started before the archive was opened
    with pytest.raises(ArchiveFrozenError):
        arc.open()
    assert not (tmp_path / "archive_frozen.sqlite3").exists()
    arc.thaw_writes()
    arc.open()
    assert arc.is_open
    arc.close()


def test_implausible_stop_time_is_billed_by_start_time_and_flagged(archive: Archive) -> None:
    epoch = _charge(1, kwh="10", price="35")
    epoch["stoppedAt"] = "1970-01-01T00:00:00Z"  # a sentinel, not a real stop
    far = _charge(2, kwh="5", price="17.50")
    far["stoppedAt"] = "2999-01-01T00:00:00Z"
    archive.commit_fetched([epoch, far], NOW, NOW)
    for charge_id in (1, 2):
        stored = archive.get_charge(charge_id)
        assert stored is not None and stored.record.stopped_at is None
    snapshot = build_snapshot(archive, CPH, NOW, timedelta(hours=6))
    # Neither charge disappears: both count in the month they started in.
    assert snapshot.current.session_count == 2
    assert snapshot.current.energy_kwh == Decimal(15)
    assert ISSUE_MISSING_STOP_TIME in snapshot.current.issues
    assert snapshot.unplaced_charges == 0
    assert snapshot.last_charge is None


def test_charges_that_belong_to_no_month_are_counted(archive: Archive) -> None:
    later = _charge(1, stopped_at=utc(2027, 3, 1, 9), updated_at=utc(2027, 3, 1, 9))
    undated = _charge(2)
    for key in ("createdAt", "startedAt", "stoppedAt"):
        undated[key] = None
    charging = _charge(3, stopped_at=None, state="charging")  # in progress: not counted
    normal = _charge(4)
    archive.commit_fetched([later, undated, charging, normal], NOW, NOW)
    snapshot = build_snapshot(archive, CPH, NOW, timedelta(hours=6))
    assert snapshot.unplaced_charges == 2
    assert snapshot.current.session_count == 1
    # A stop time after the current month is not the latest charge.
    assert snapshot.last_charge is not None
    assert snapshot.last_charge.record.charge_id == 4
    # It is counted in its own month once that month has come.
    later_now = utc(2027, 3, 15, 12)
    assert build_snapshot(archive, CPH, later_now, timedelta(hours=6)).unplaced_charges == 1


def test_implausible_stop_times_do_not_break_the_month_list(archive: Archive) -> None:
    old = _charge(2, created_at=utc(1999, 6, 1, 8), started_at=utc(1999, 6, 1, 8),
                  stopped_at=utc(1999, 6, 1, 9), updated_at=utc(1999, 6, 1, 9))
    sentinel = _charge(3)
    sentinel["stoppedAt"] = "0001-01-01T00:00:00+01:00"
    archive.commit_fetched([_charge(1), old, sentinel, _charge(4)], NOW, NOW)
    assert archive.counts()["total"] == 4
    # A stop time stored before the plausible range existed (e.g. an archive
    # restored from a development build) does not stretch the list either.
    assert archive._conn is not None
    archive._conn.execute(
        "UPDATE charges SET stopped_ts = ? WHERE charge_id = 4", (utc(1999, 6, 1, 9).timestamp(),)
    )
    # The list starts at the oldest plausible session, not in 1999 or year 1.
    assert available_months(archive, CPH, NOW) == ["2026-11"]
    # The undated 1999 charge and the stored 1999 stop belong to no month.
    snapshot = build_snapshot(archive, CPH, NOW, timedelta(hours=6))
    assert snapshot.unplaced_charges == 2
    _name, data = export_csv(
        archive, tz=CPH, now=NOW, stale_after=timedelta(hours=6), month=None, dialect="standard"
    )
    assert data.decode().count("\r\n") >= 2
