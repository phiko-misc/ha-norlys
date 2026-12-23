"""Local, indexed SQLite archive of Monta charging sessions.

Design notes
------------
* One file per Monta account in ``<config>/norlys_public_charging/``; never
  inside ``custom_components`` (HACS updates replace that folder).
* All methods are *blocking* and must run in an executor thread. Every public
  method refuses to run inside an asyncio event loop.
* One connection guarded by a lock; explicit ``BEGIN IMMEDIATE`` transactions
  make every verified window commit atomic.
* Journal mode DELETE (not WAL) keeps the archive a single self-contained file
  for Home Assistant backups. Writes can be frozen while a backup runs.
* Rows are never deleted because the API stops returning them; they are only
  flagged with ``missing_since``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
import functools
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any

from .billing import (
    FINAL_STATE,
    ORIGIN_MANUAL,
    ORIGIN_NORLYS,
    EnergySurcharge,
    MonthExtras,
    PlanTerms,
    add_months,
    is_valid_month,
    surcharge_mismatches,
    to_decimal,
)
from .const import RATE_STATUS_PUBLISHED
from .models import (
    ChargeRecord,
    InvalidChargeError,
    dump_json,
    format_datetime,
    load_json,
    merge_unreadable_from,
    merge_unreadable_until,
    parse_charge,
    parse_datetime,
    unreadable_from,
    unreadable_until,
)

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 4
FREEZE_MAX_SECONDS = 30 * 60
# After FREEZE_MAX_SECONDS, writes stay paused only while Home Assistant's backup
# manager reports a backup; it is asked again this often.
FREEZE_POLL_SECONDS = 60
# Writes resume after this long even if the backup manager still reports a
# backup (e.g. a backup created by Home Assistant's backup manager whose
# Supervisor job never ends).
FREEZE_ABSOLUTE_MAX_SECONDS = 6 * 60 * 60
# Charges this close to a window edge are not flagged as missing: the
# neighbouring window covers them and API timestamp precision is seconds.
MISSING_EDGE_MARGIN_SECONDS = 1.0

JOB_PENDING = "pending"
JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
ACTIVE_JOB_STATES = (JOB_PENDING, JOB_RUNNING)

KIND_DISCOVERY = "discovery"
KIND_IMPORT = "import"
KIND_PROBE = "probe"
KIND_OPEN_SESSION = "open_session"
KIND_GAP = "gap"
KIND_FULL_CHECK = "full_check"
# Lower number = higher priority.
JOB_PRIORITY: dict[str, int] = {
    KIND_DISCOVERY: 0,
    KIND_IMPORT: 1,
    KIND_PROBE: 2,
    KIND_OPEN_SESSION: 3,
    KIND_GAP: 4,
    KIND_FULL_CHECK: 5,
}


class ArchiveError(Exception):
    """Base archive error."""


class ArchiveClosedError(ArchiveError):
    """The archive is not open."""


class ArchiveVersionError(ArchiveError):
    """The archive was written by a newer version of the integration."""


class ArchiveFrozenError(ArchiveError):
    """The archive cannot be opened while a backup pauses writes."""


class ArchiveAccountMismatchError(ArchiveError):
    """The archive file belongs to another account."""


def _assert_not_in_event_loop() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(
        "Blocking archive I/O was called from the event loop; "
        "use hass.async_add_executor_job"
    )


def _reader[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        self = args[0]
        _assert_not_in_event_loop()
        with self._lock:  # type: ignore[attr-defined]
            if self._conn is None:  # type: ignore[attr-defined]
                raise ArchiveClosedError("Archive is closed")
            return func(*args, **kwargs)

    return wrapper


def _writer[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        self = args[0]
        _assert_not_in_event_loop()
        deadline = self._frozen_since + FREEZE_MAX_SECONDS  # type: ignore[attr-defined]
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            if not self._writes_allowed.wait(timeout=remaining):  # type: ignore[attr-defined]
                next_deadline = self._keep_frozen_until()  # type: ignore[attr-defined]
                if next_deadline is not None:
                    deadline = next_deadline
                    continue
            with self._lock:  # type: ignore[attr-defined]
                if not self._writes_allowed.is_set():  # type: ignore[attr-defined]
                    continue  # a backup froze writes between the gate and the lock
                if self._conn is None:  # type: ignore[attr-defined]
                    raise ArchiveClosedError("Archive is closed")
                return func(*args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

MIGRATIONS: dict[int, tuple[str | Callable[[sqlite3.Connection], None], ...]] = {
    1: (
        """CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
        """CREATE TABLE charges (
            charge_id INTEGER PRIMARY KEY,
            created_at TEXT, created_ts REAL,
            updated_at TEXT, updated_ts REAL,
            started_at TEXT, started_ts REAL,
            stopped_at TEXT, stopped_ts REAL,
            state TEXT,
            consumed_kwh TEXT,
            price TEXT,
            currency TEXT,
            stop_reason TEXT,
            failure_reason TEXT,
            charge_point_id INTEGER,
            human_readable_id TEXT,
            raw_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            missing_since TEXT,
            covered INTEGER,
            coverage_note TEXT,
            open_checks INTEGER NOT NULL DEFAULT 0,
            next_open_check_at TEXT
        )""",
        "CREATE INDEX ix_charges_stopped_ts ON charges(stopped_ts)",
        "CREATE INDEX ix_charges_created_ts ON charges(created_ts)",
        "CREATE INDEX ix_charges_state ON charges(state)",
        """CREATE TABLE charge_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            charge_id INTEGER NOT NULL,
            replaced_at TEXT NOT NULL,
            old_updated_at TEXT, new_updated_at TEXT,
            old_state TEXT, new_state TEXT,
            old_consumed_kwh TEXT, new_consumed_kwh TEXT,
            old_price TEXT, new_price TEXT,
            old_currency TEXT, new_currency TEXT,
            old_stopped_at TEXT, new_stopped_at TEXT
        )""",
        "CREATE INDEX ix_revisions_charge ON charge_revisions(charge_id)",
        """CREATE TABLE windows (
            window_key TEXT PRIMARY KEY,
            from_utc TEXT NOT NULL,
            to_utc TEXT NOT NULL,
            verified_at TEXT,
            verified_closed INTEGER NOT NULL DEFAULT 0,
            item_count INTEGER
        )""",
        """CREATE TABLE jobs (
            job_id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            window_key TEXT,
            from_utc TEXT,
            to_utc TEXT,
            charge_id INTEGER,
            run_id TEXT,
            status TEXT NOT NULL,
            next_page INTEGER NOT NULL DEFAULT 0,
            expected_total INTEGER,
            expected_pages INTEGER,
            per_page INTEGER,
            attempts INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            not_before TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT
        )""",
        "CREATE INDEX ix_jobs_status ON jobs(status, kind)",
        """CREATE TABLE job_items (
            job_id INTEGER NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
            charge_id INTEGER NOT NULL,
            page INTEGER NOT NULL,
            raw_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (job_id, charge_id)
        )""",
        """CREATE TABLE plan_terms (
            term_id INTEGER PRIMARY KEY AUTOINCREMENT,
            valid_from TEXT NOT NULL,
            valid_to TEXT,
            plan_name TEXT NOT NULL,
            included_kwh TEXT NOT NULL,
            subscription_dkk TEXT NOT NULL,
            monthly_fees_dkk TEXT,
            eligibility_confirmed INTEGER NOT NULL,
            note TEXT,
            created_at TEXT NOT NULL,
            superseded_at TEXT
        )""",
        """CREATE TABLE energy_surcharges (
            month TEXT PRIMARY KEY,
            rate_dkk_per_kwh TEXT NOT NULL,
            status TEXT NOT NULL,
            source TEXT,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE month_extras (
            month TEXT PRIMARY KEY,
            fees_dkk TEXT,
            invoiced_dkk TEXT,
            invoice_confirmed INTEGER NOT NULL DEFAULT 0,
            note TEXT,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE stat_hours (
            hour_ts REAL PRIMARY KEY
        )""",
        """CREATE TABLE settings_audit (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            changed_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            item_key TEXT,
            old_value TEXT,
            new_value TEXT
        )""",
    ),
    # Charges without a usable id: counted per job and per createdAt window so
    # the pagination checks still add up and the months can be flagged.
    2: (
        "ALTER TABLE windows ADD COLUMN unreadable_items INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE jobs ADD COLUMN unreadable_items INTEGER NOT NULL DEFAULT 0",
    ),
    # The earliest and latest time those charges can be billed at. Development
    # builds of schema 2 may already have unreadable_until: add what is missing.
    3: (lambda conn: _add_unreadable_times(conn),),
    # Who set a month's energy surcharge: the user (all earlier rates) or the
    # import from norlys.dk, which never overwrites a rate the user published.
    4: (
        "ALTER TABLE energy_surcharges ADD COLUMN origin TEXT NOT NULL "
        f"DEFAULT '{ORIGIN_MANUAL}'",
    ),
}


def _add_missing_columns(
    conn: sqlite3.Connection, table: str, columns: Sequence[str]
) -> list[str]:
    """Add nullable TEXT columns unless already present; returns those added."""
    present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    added = [column for column in columns if column not in present]
    for column in added:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    return added


def _add_unreadable_times(conn: sqlite3.Connection) -> None:
    """Migration 3. A count stored without its times must not read as known."""
    added = _add_missing_columns(conn, "windows", ("unreadable_until", "unreadable_from"))
    if "unreadable_until" in added:
        # Unknown: the charges may still be open.
        conn.execute("UPDATE windows SET unreadable_until = 'open' WHERE unreadable_items > 0")
    if added:
        # The earliest time cannot be guessed: read these months again soon.
        conn.execute("UPDATE windows SET verified_at = NULL WHERE unreadable_items > 0")
    if _add_missing_columns(conn, "jobs", ("unreadable_until", "unreadable_from")):
        # Staged pages lack the times of their unreadable charges: start the
        # affected jobs again from the first page.
        affected = (
            "unreadable_items > 0 AND status IN "
            f"('{JOB_PENDING}', '{JOB_RUNNING}')"
        )
        conn.execute(
            f"DELETE FROM job_items WHERE job_id IN (SELECT job_id FROM jobs WHERE {affected})"
        )
        conn.execute(
            "UPDATE jobs SET next_page = 0, expected_total = NULL, expected_pages = NULL, "
            "per_page = NULL, started_at = NULL, unreadable_items = 0, "
            f"unreadable_until = NULL, unreadable_from = NULL WHERE {affected}"
        )


# ---------------------------------------------------------------------------
# Row types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SurchargeImportResult:
    """Outcome of storing rates published by Norlys."""

    changed: list[str]
    mismatches: dict[str, tuple[Decimal, Decimal]]


@dataclass(frozen=True, slots=True)
class StoredCharge:
    """A charge as stored in the archive."""

    record: ChargeRecord
    first_seen_at: datetime
    last_seen_at: datetime
    missing_since: datetime | None
    covered: bool | None
    coverage_note: str | None
    open_checks: int = 0


@dataclass(slots=True)
class CommitStats:
    """Result of committing fetched charges."""

    received: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    stale: int = 0
    invalid: int = 0
    missing_marked: int = 0
    missing_cleared: int = 0
    changed_ids: set[int] = field(default_factory=set)
    # Unreadable charges per window after the commit.
    unreadable_windows: dict[str, int] = field(default_factory=dict)

    @property
    def changed(self) -> bool:
        """Return True if anything visible changed."""
        return bool(
            self.inserted or self.updated or self.missing_marked or self.missing_cleared
        )


@dataclass(frozen=True, slots=True)
class WindowSpec:
    """A createdAt window (one local calendar month) touched by a commit."""

    window_key: str
    from_utc: datetime
    to_utc: datetime
    fully_covered: bool
    # Charges in the window that Monta returned without a usable id, and the
    # latest and earliest time they can be billed at (see
    # models.unreadable_until and models.unreadable_from).
    unreadable_items: int = 0
    unreadable_until: str | None = None
    unreadable_from: str | None = None
    # How far the pass reached (None: the whole window). A pass that neither
    # covers the whole window nor reaches the commit time cannot lower the
    # window's unreadable count.
    covered_to: datetime | None = None


@dataclass(frozen=True, slots=True)
class WindowRow:
    """Verification state of one createdAt window."""

    window_key: str
    from_utc: datetime
    to_utc: datetime
    verified_at: datetime | None
    verified_closed: bool
    item_count: int | None
    unreadable_items: int = 0
    unreadable_until: str | None = None
    unreadable_from: str | None = None


@dataclass(frozen=True, slots=True)
class JobRow:
    """A persisted background job."""

    job_id: int
    kind: str
    window_key: str | None
    from_utc: datetime | None
    to_utc: datetime | None
    charge_id: int | None
    run_id: str | None
    status: str
    next_page: int
    expected_total: int | None
    expected_pages: int | None
    per_page: int | None
    attempts: int
    errors: int
    last_error: str | None
    not_before: datetime | None
    created_at: datetime
    updated_at: datetime
    unreadable_items: int = 0
    unreadable_until: str | None = None
    unreadable_from: str | None = None


PAGE_OK = "ok"
PAGE_INCONSISTENT = "inconsistent"
PAGE_DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class PageOutcome:
    """Result of staging one page."""

    status: str
    done: bool = False
    staged_total: int = 0
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """One change to billing settings."""

    changed_at: datetime
    kind: str
    item_key: str | None
    old_value: Any
    new_value: Any


def _iso(value: datetime | None) -> str | None:
    return format_datetime(value)


def _ts(value: datetime | None) -> float | None:
    return value.timestamp() if value is not None else None


def _dec_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _row_to_record(row: sqlite3.Row, *, with_raw: bool = False) -> ChargeRecord:
    raw: Mapping[str, Any] = {}
    if with_raw:
        try:
            raw = load_json(row["raw_json"])
        except ValueError:
            raw = {}
    return ChargeRecord(
        charge_id=row["charge_id"],
        created_at=parse_datetime(row["created_at"]),
        updated_at=parse_datetime(row["updated_at"]),
        started_at=parse_datetime(row["started_at"]),
        stopped_at=parse_datetime(row["stopped_at"]),
        state=row["state"],
        consumed_kwh=to_decimal(row["consumed_kwh"]),
        price=to_decimal(row["price"]),
        currency=row["currency"],
        stop_reason=row["stop_reason"],
        failure_reason=row["failure_reason"],
        charge_point_id=row["charge_point_id"],
        human_readable_id=row["human_readable_id"],
        raw=raw,
    )


def _row_to_stored(row: sqlite3.Row) -> StoredCharge:
    covered = row["covered"]
    return StoredCharge(
        record=_row_to_record(row),
        first_seen_at=parse_datetime(row["first_seen_at"]) or datetime.now(UTC),
        last_seen_at=parse_datetime(row["last_seen_at"]) or datetime.now(UTC),
        missing_since=parse_datetime(row["missing_since"]),
        covered=None if covered is None else bool(covered),
        coverage_note=row["coverage_note"],
        open_checks=row["open_checks"],
    )


def _row_to_job(row: sqlite3.Row) -> JobRow:
    return JobRow(
        job_id=row["job_id"],
        kind=row["kind"],
        window_key=row["window_key"],
        from_utc=parse_datetime(row["from_utc"]),
        to_utc=parse_datetime(row["to_utc"]),
        charge_id=row["charge_id"],
        run_id=row["run_id"],
        status=row["status"],
        next_page=row["next_page"],
        expected_total=row["expected_total"],
        expected_pages=row["expected_pages"],
        per_page=row["per_page"],
        attempts=row["attempts"],
        errors=row["errors"],
        last_error=row["last_error"],
        not_before=parse_datetime(row["not_before"]),
        created_at=parse_datetime(row["created_at"]) or datetime.now(UTC),
        updated_at=parse_datetime(row["updated_at"]) or datetime.now(UTC),
        unreadable_items=row["unreadable_items"],
        unreadable_until=row["unreadable_until"],
        unreadable_from=row["unreadable_from"],
    )


_CHARGE_COLUMNS = (
    "charge_id, created_at, created_ts, updated_at, updated_ts, started_at, "
    "started_ts, stopped_at, stopped_ts, state, consumed_kwh, price, currency, "
    "stop_reason, failure_reason, charge_point_id, human_readable_id, raw_json, "
    "fetched_at, first_seen_at, last_seen_at, missing_since, covered, "
    "coverage_note, open_checks, next_open_check_at"
)


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------


class Archive:
    """SQLite archive for one Monta account."""

    def __init__(self, path: Path | str, account_key: str) -> None:
        """Initialize (does not touch the disk)."""
        self.path = Path(path)
        self.account_key = account_key
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._writes_allowed = threading.Event()
        self._writes_allowed.set()
        self._still_frozen: Callable[[], bool] | None = None
        self._frozen_since = time.monotonic()
        self._freeze_warned = False
        self._freeze_lock = threading.Lock()
        self._freeze_generation = 0

    # -- lifecycle -------------------------------------------------------------

    def open(self) -> None:
        """Open (and create or migrate) the archive. Blocking."""
        _assert_not_in_event_loop()
        with self._lock:
            if self._conn is not None:
                return
            if not self._writes_allowed.is_set():
                # Opening can create or migrate the file: not during a backup.
                raise ArchiveFrozenError("Archive writes are paused for a backup")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path, timeout=30, check_same_thread=False, isolation_level=None
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = FULL")
                self._migrate(conn)
                self._check_account(conn)
            except BaseException:
                conn.close()
                raise
            self._conn = conn

    def close(self) -> None:
        """Close the archive. Blocking."""
        _assert_not_in_event_loop()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
            self._writes_allowed.set()

    @property
    def is_open(self) -> bool:
        """Return True if the archive is open."""
        return self._conn is not None

    def _migrate(self, conn: sqlite3.Connection) -> None:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise ArchiveVersionError(
                f"Archive schema {current} is newer than supported {SCHEMA_VERSION}"
            )
        if current == SCHEMA_VERSION:
            return
        if current > 0:
            # Keep a copy of the previous schema version before migrating.
            backup = self.path.with_name(f"{self.path.name}.schema{current}.bak")
            if not backup.exists():
                shutil.copy2(self.path, backup)
        for version in range(current + 1, SCHEMA_VERSION + 1):
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in MIGRATIONS[version]:
                    if callable(statement):
                        statement(conn)
                    else:
                        conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")
                if version == 1:
                    now = _iso(datetime.now(UTC))
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES (?, ?)",
                        ("account_key", json.dumps(self.account_key)),
                    )
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES (?, ?)",
                        ("created_at", json.dumps(now)),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            _LOGGER.debug("Archive migrated to schema %s", version)

    def _check_account(self, conn: sqlite3.Connection) -> None:
        row = conn.execute("SELECT value FROM meta WHERE key = 'account_key'").fetchone()
        stored = json.loads(row["value"]) if row else None
        if stored != self.account_key:
            raise ArchiveAccountMismatchError("Archive belongs to another account")

    @contextmanager
    def _tx(self) -> Any:
        assert self._conn is not None
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    @_reader
    def schema_version(self) -> int:
        """Return the schema version stored in the archive file."""
        assert self._conn is not None
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    # -- backup freeze -----------------------------------------------------------

    def freeze_writes(self, still_frozen: Callable[[], bool] | None = None) -> None:
        """Block new write transactions and wait for a running one. Blocking.

        Writes resume on their own after FREEZE_MAX_SECONDS unless
        ``still_frozen`` (called from the writing thread) reports that the
        backup is still running, and after FREEZE_ABSOLUTE_MAX_SECONDS in any
        case.
        """
        _assert_not_in_event_loop()
        with self._freeze_lock:
            self._still_frozen = still_frozen
            self._frozen_since = time.monotonic()
            self._freeze_warned = False
            self._freeze_generation += 1
            self._writes_allowed.clear()
        with self._lock:
            pass

    def thaw_writes(self) -> None:
        """Allow writes again."""
        with self._freeze_lock:  # held only briefly, never around I/O
            self._still_frozen = None
            self._writes_allowed.set()

    def _keep_frozen_until(self) -> float | None:
        """Called by a writer whose wait ran out. Blocking (writer thread).

        Return the time until which the writer waits again, or None once
        writes are allowed (they are resumed here if the freeze has lasted
        too long).
        """
        with self._freeze_lock:
            if self._writes_allowed.is_set():
                return None
            since = self._frozen_since
            generation = self._freeze_generation
        now = time.monotonic()
        frozen_for = now - since
        if frozen_for < FREEZE_MAX_SECONDS:
            # The writer read the start of an earlier freeze.
            return since + FREEZE_MAX_SECONDS
        # Asked without the freeze lock: the check reads the backup manager.
        if frozen_for < FREEZE_ABSOLUTE_MAX_SECONDS and self._backup_still_running():
            if not self._freeze_warned:
                self._freeze_warned = True
                _LOGGER.warning(
                    "Archive writes have been paused for %d minutes while Home Assistant "
                    "creates a backup; they resume when it ends, after %d hours at most",
                    frozen_for // 60,
                    FREEZE_ABSOLUTE_MAX_SECONDS // 3600,
                )
            return min(now + FREEZE_POLL_SECONDS, since + FREEZE_ABSOLUTE_MAX_SECONDS)
        with self._freeze_lock:
            if self._freeze_generation != generation:
                # A new backup froze writes meanwhile: wait for that one.
                return self._frozen_since + FREEZE_MAX_SECONDS
            if self._writes_allowed.is_set():
                return None
            self._writes_allowed.set()
        if frozen_for >= FREEZE_ABSOLUTE_MAX_SECONDS:
            _LOGGER.warning(
                "Archive writes were paused for %d hours for a backup that has not ended; "
                "resuming",
                FREEZE_ABSOLUTE_MAX_SECONDS // 3600,
            )
        else:
            _LOGGER.warning("Archive writes were frozen for too long; resuming")
        return None

    def _backup_still_running(self) -> bool:
        check = self._still_frozen
        if check is None or self._writes_allowed.is_set():
            return False
        try:
            return bool(check())
        except Exception:  # never let a status check break writes
            return False

    # -- meta ------------------------------------------------------------------

    @_reader
    def get_meta(self, key: str, default: Any = None) -> Any:
        """Return a JSON meta value."""
        assert self._conn is not None
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    @_reader
    def get_all_meta(self) -> dict[str, Any]:
        """Return all meta values."""
        assert self._conn is not None
        return {
            row["key"]: json.loads(row["value"])
            for row in self._conn.execute("SELECT key, value FROM meta")
        }

    @_writer
    def set_meta(self, values: Mapping[str, Any]) -> None:
        """Set several meta values in one transaction (None deletes)."""
        with self._tx() as conn:
            self._set_meta(conn, values)

    @staticmethod
    def _set_meta(conn: sqlite3.Connection, values: Mapping[str, Any]) -> None:
        for key, value in values.items():
            if value is None:
                conn.execute("DELETE FROM meta WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value)),
                )

    # -- charges: writing --------------------------------------------------------

    def _upsert(
        self,
        conn: sqlite3.Connection,
        record: ChargeRecord,
        raw_json: str,
        fetched_at: datetime,
        now: datetime,
        stats: CommitStats,
    ) -> None:
        row = conn.execute(
            "SELECT updated_ts, updated_at, state, consumed_kwh, price, currency, "
            "stopped_at, raw_json, fetched_at, missing_since FROM charges WHERE charge_id = ?",
            (record.charge_id,),
        ).fetchone()
        now_iso = _iso(now)
        fetched_iso = _iso(fetched_at)
        values = (
            _iso(record.created_at),
            _ts(record.created_at),
            _iso(record.updated_at),
            _ts(record.updated_at),
            _iso(record.started_at),
            _ts(record.started_at),
            _iso(record.stopped_at),
            _ts(record.stopped_at),
            record.state,
            _dec_text(record.consumed_kwh),
            _dec_text(record.price),
            record.currency,
            record.stop_reason,
            record.failure_reason,
            record.charge_point_id,
            record.human_readable_id,
            raw_json,
            fetched_iso,
        )
        if row is None:
            conn.execute(
                "INSERT INTO charges (created_at, created_ts, updated_at, updated_ts, "
                "started_at, started_ts, stopped_at, stopped_ts, state, consumed_kwh, "
                "price, currency, stop_reason, failure_reason, charge_point_id, "
                "human_readable_id, raw_json, fetched_at, charge_id, first_seen_at, "
                "last_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*values, record.charge_id, now_iso, now_iso),
            )
            stats.inserted += 1
            stats.changed_ids.add(record.charge_id)
            return

        incoming = _ts(record.updated_at)
        stored = row["updated_ts"]
        stored_fetched = parse_datetime(row["fetched_at"])
        newer: bool
        if incoming is not None and stored is not None:
            if incoming != stored:
                newer = incoming > stored
            else:
                # Same updatedAt: the later fetch wins.
                newer = stored_fetched is None or fetched_at >= stored_fetched
        elif incoming is None and stored is not None:
            # Cannot prove that a response without updatedAt is newer.
            newer = False
        elif incoming is not None:
            newer = True
        else:
            newer = stored_fetched is None or fetched_at >= stored_fetched

        # Returned by the API again: no longer missing - unless the flag was
        # set by a pass that ran after this item was fetched (a slow job
        # committing older pages must not undo a newer observation).
        missing_since = parse_datetime(row["missing_since"])
        keep_missing = missing_since is not None and missing_since > fetched_at
        missing_value = row["missing_since"] if keep_missing else None
        if missing_since is not None and not keep_missing:
            stats.missing_cleared += 1
            stats.changed_ids.add(record.charge_id)
        if not newer:
            conn.execute(
                "UPDATE charges SET last_seen_at = ?, missing_since = ? WHERE charge_id = ?",
                (now_iso, missing_value, record.charge_id),
            )
            stats.stale += 1
            return
        if row["raw_json"] == raw_json:
            conn.execute(
                "UPDATE charges SET last_seen_at = ?, missing_since = ?, fetched_at = ? "
                "WHERE charge_id = ?",
                (now_iso, missing_value, fetched_iso, record.charge_id),
            )
            stats.unchanged += 1
            return

        new_kwh = _dec_text(record.consumed_kwh)
        new_price = _dec_text(record.price)
        new_stopped = _iso(record.stopped_at)
        if (
            row["state"] != record.state
            or row["consumed_kwh"] != new_kwh
            or row["price"] != new_price
            or row["currency"] != record.currency
            or row["stopped_at"] != new_stopped
        ):
            conn.execute(
                "INSERT INTO charge_revisions (charge_id, replaced_at, old_updated_at, "
                "new_updated_at, old_state, new_state, old_consumed_kwh, new_consumed_kwh, "
                "old_price, new_price, old_currency, new_currency, old_stopped_at, "
                "new_stopped_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.charge_id,
                    now_iso,
                    row["updated_at"],
                    _iso(record.updated_at),
                    row["state"],
                    record.state,
                    row["consumed_kwh"],
                    new_kwh,
                    row["price"],
                    new_price,
                    row["currency"],
                    record.currency,
                    row["stopped_at"],
                    new_stopped,
                ),
            )
        conn.execute(
            "UPDATE charges SET created_at = ?, created_ts = ?, updated_at = ?, "
            "updated_ts = ?, started_at = ?, started_ts = ?, stopped_at = ?, "
            "stopped_ts = ?, state = ?, consumed_kwh = ?, price = ?, currency = ?, "
            "stop_reason = ?, failure_reason = ?, charge_point_id = ?, "
            "human_readable_id = ?, raw_json = ?, fetched_at = ?, last_seen_at = ?, "
            "missing_since = ? WHERE charge_id = ?",
            (*values, now_iso, missing_value, record.charge_id),
        )
        if record.state == FINAL_STATE:
            conn.execute(
                "UPDATE charges SET next_open_check_at = NULL WHERE charge_id = ?",
                (record.charge_id,),
            )
        stats.updated += 1
        stats.changed_ids.add(record.charge_id)

    def _commit_items(
        self,
        conn: sqlite3.Connection,
        items: Iterable[tuple[str, datetime]],
        now: datetime,
        *,
        verified_range: tuple[datetime, datetime] | None,
        windows: Sequence[WindowSpec],
    ) -> CommitStats:
        stats = CommitStats()
        seen: set[int] = set()
        for raw_json, fetched_at in items:
            stats.received += 1
            try:
                payload = load_json(raw_json)
                record = parse_charge(payload)
            except (ValueError, InvalidChargeError):
                stats.invalid += 1
                continue
            seen.add(record.charge_id)
            self._upsert(conn, record, dump_json(payload), fetched_at, now, stats)

        if verified_range is not None:
            start, end = verified_range
            lo = start.timestamp() + MISSING_EDGE_MARGIN_SECONDS
            hi = end.timestamp() - MISSING_EDGE_MARGIN_SECONDS
            rows = conn.execute(
                "SELECT charge_id FROM charges WHERE created_ts >= ? AND created_ts <= ? "
                "AND missing_since IS NULL",
                (lo, hi),
            ).fetchall()
            now_iso = _iso(now)
            for row in rows:
                if row["charge_id"] not in seen:
                    conn.execute(
                        "UPDATE charges SET missing_since = ? WHERE charge_id = ?",
                        (now_iso, row["charge_id"]),
                    )
                    stats.missing_marked += 1
                    stats.changed_ids.add(row["charge_id"])

        for window in windows:
            count = conn.execute(
                "SELECT COUNT(*) FROM charges WHERE created_ts >= ? AND created_ts <= ? "
                "AND missing_since IS NULL",
                (window.from_utc.timestamp(), window.to_utc.timestamp()),
            ).fetchone()[0]
            closed = 1 if window.fully_covered and now >= window.to_utc else 0
            unreadable = window.unreadable_items
            until, first = window.unreadable_until, window.unreadable_from
            if not window.fully_covered and (
                window.covered_to is None or window.covered_to < now
            ):
                # A pass over part of the window (e.g. a delayed job for what
                # was then the current month) may have missed charges: it can
                # add to the count but not clear it.
                previous = conn.execute(
                    "SELECT unreadable_items, unreadable_until, unreadable_from FROM windows "
                    "WHERE window_key = ?",
                    (window.window_key,),
                ).fetchone()
                if previous is not None and previous["unreadable_items"]:
                    unreadable = max(unreadable, previous["unreadable_items"])
                    until = merge_unreadable_until(until, previous["unreadable_until"])
                    first = merge_unreadable_from(first, previous["unreadable_from"])
            # Otherwise the latest pass decides: once Monta returns the charge
            # with a usable id, the window no longer counts it.
            conn.execute(
                "INSERT INTO windows (window_key, from_utc, to_utc, verified_at, "
                "verified_closed, item_count, unreadable_items, unreadable_until, "
                "unreadable_from) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(window_key) DO UPDATE SET from_utc = excluded.from_utc, "
                "to_utc = excluded.to_utc, verified_at = excluded.verified_at, "
                "verified_closed = MAX(windows.verified_closed, excluded.verified_closed), "
                "item_count = excluded.item_count, "
                "unreadable_items = excluded.unreadable_items, "
                "unreadable_until = excluded.unreadable_until, "
                "unreadable_from = excluded.unreadable_from",
                (
                    window.window_key,
                    _iso(window.from_utc),
                    _iso(window.to_utc),
                    _iso(now),
                    closed,
                    count,
                    unreadable,
                    until if unreadable else None,
                    first if unreadable else None,
                ),
            )
            stats.unreadable_windows[window.window_key] = unreadable
        return stats

    @_writer
    def commit_fetched(
        self,
        payloads: Sequence[Mapping[str, Any]],
        fetched_at: datetime,
        now: datetime,
        *,
        verified_range: tuple[datetime, datetime] | None = None,
        windows: Sequence[WindowSpec] = (),
        meta: Mapping[str, Any] | None = None,
    ) -> CommitStats:
        """Atomically upsert charges fetched in one verified pass."""
        with self._tx() as conn:
            stats = self._commit_items(
                conn,
                ((dump_json(payload), fetched_at) for payload in payloads),
                now,
                verified_range=verified_range,
                windows=windows,
            )
            if meta:
                self._set_meta(conn, meta)
        return stats

    @_writer
    def mark_missing(self, charge_id: int, now: datetime) -> bool:
        """Flag a charge as no longer returned by the API (never deletes)."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE charges SET missing_since = COALESCE(missing_since, ?) "
                "WHERE charge_id = ?",
                (_iso(now), charge_id),
            )
            return bool(cur.rowcount > 0)

    @_writer
    def schedule_open_check(
        self, charge_id: int, next_check_at: datetime, *, checked: bool = True
    ) -> None:
        """Record when to check an open session again.

        ``checked`` is False when the check could not be made (network, rate
        limit, API error): the session's check schedule then does not advance.
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE charges SET open_checks = open_checks + ?, next_open_check_at = ? "
                "WHERE charge_id = ?",
                (1 if checked else 0, _iso(next_check_at), charge_id),
            )

    @_writer
    def set_coverage(
        self, charge_id: int, covered: bool | None, note: str | None, now: datetime
    ) -> bool:
        """Manually mark a session as (not) covered by the package."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT covered, coverage_note FROM charges WHERE charge_id = ?", (charge_id,)
            ).fetchone()
            if row is None:
                return False
            new_value = None if covered is None else int(covered)
            conn.execute(
                "UPDATE charges SET covered = ?, coverage_note = ? WHERE charge_id = ?",
                (new_value, note, charge_id),
            )
            self._audit(
                conn,
                now,
                "session_coverage",
                str(charge_id),
                {"covered": row["covered"], "note": row["coverage_note"]},
                {"covered": new_value, "note": note},
            )
            return True

    # -- charges: reading ----------------------------------------------------------

    @_reader
    def get_charge(self, charge_id: int) -> StoredCharge | None:
        """Return one stored charge."""
        assert self._conn is not None
        row = self._conn.execute(
            f"SELECT {_CHARGE_COLUMNS} FROM charges WHERE charge_id = ?", (charge_id,)
        ).fetchone()
        return _row_to_stored(row) if row else None

    @_reader
    def month_charges(self, from_utc: datetime, to_utc: datetime) -> list[StoredCharge]:
        """Charges attributed to a local month [from, to).

        Attribution is by stoppedAt. A completed charge without stoppedAt is
        attributed by startedAt/createdAt so it is not silently dropped (the
        budget model flags it).
        """
        assert self._conn is not None
        lo, hi = from_utc.timestamp(), to_utc.timestamp()
        rows = self._conn.execute(
            f"SELECT {_CHARGE_COLUMNS} FROM charges WHERE stopped_ts >= ? AND stopped_ts < ? "
            f"UNION ALL SELECT {_CHARGE_COLUMNS} FROM charges WHERE stopped_ts IS NULL "
            "AND state = ? AND COALESCE(started_ts, created_ts) >= ? "
            "AND COALESCE(started_ts, created_ts) < ?",
            (lo, hi, FINAL_STATE, lo, hi),
        ).fetchall()
        return [_row_to_stored(row) for row in rows]

    @_reader
    def active_charges(self) -> list[StoredCharge]:
        """Charges without stoppedAt that are not completed (in progress)."""
        assert self._conn is not None
        rows = self._conn.execute(
            f"SELECT {_CHARGE_COLUMNS} FROM charges WHERE stopped_ts IS NULL "
            "AND (state IS NULL OR state != ?) ORDER BY created_ts DESC LIMIT 20",
            (FINAL_STATE,),
        ).fetchall()
        return [_row_to_stored(row) for row in rows]

    @_reader
    def latest_stopped_charge(self, before: datetime | None = None) -> StoredCharge | None:
        """The most recently stopped charge (stopped before ``before``, if given)."""
        assert self._conn is not None
        limit = before.timestamp() if before is not None else None
        row = self._conn.execute(
            f"SELECT {_CHARGE_COLUMNS} FROM charges WHERE stopped_ts IS NOT NULL "
            "AND (? IS NULL OR stopped_ts < ?) "
            "ORDER BY stopped_ts DESC, charge_id DESC LIMIT 1",
            (limit, limit),
        ).fetchone()
        return _row_to_stored(row) if row else None

    @_reader
    def unplaced_count(self, not_before: datetime, before: datetime) -> int:
        """Number of charges that belong to no month in [not_before, before).

        These are charges whose attribution time (stoppedAt, or startedAt or
        createdAt for a completed charge without stoppedAt) lies outside the
        range, and completed charges without any usable time.
        """
        assert self._conn is not None
        lo, hi = not_before.timestamp(), before.timestamp()
        row = self._conn.execute(
            "SELECT COUNT(*) FROM charges WHERE "
            "(stopped_ts IS NOT NULL AND (stopped_ts < ? OR stopped_ts >= ?)) "
            "OR (stopped_ts IS NULL AND state = ? AND ("
            "COALESCE(started_ts, created_ts) IS NULL "
            "OR COALESCE(started_ts, created_ts) < ? "
            "OR COALESCE(started_ts, created_ts) >= ?))",
            (lo, hi, FINAL_STATE, lo, hi),
        ).fetchone()
        return int(row[0])

    @_reader
    def open_check_candidates(
        self, created_before: datetime, now: datetime, limit: int
    ) -> list[StoredCharge]:
        """Not-final charges created before the rolling window, due for a check."""
        assert self._conn is not None
        rows = self._conn.execute(
            f"SELECT {_CHARGE_COLUMNS} FROM charges WHERE (state IS NULL OR state != ?) "
            "AND created_ts < ? AND missing_since IS NULL "
            "AND (next_open_check_at IS NULL OR next_open_check_at <= ?) "
            "ORDER BY next_open_check_at IS NOT NULL, next_open_check_at, created_ts "
            "LIMIT ?",
            (FINAL_STATE, created_before.timestamp(), _iso(now), limit),
        ).fetchall()
        return [_row_to_stored(row) for row in rows]

    @_reader
    def open_charges_created_between(self, from_utc: datetime, to_utc: datetime) -> int:
        """Count not-final charges created in [from, to)."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT COUNT(*) FROM charges WHERE (state IS NULL OR state != ?) "
            "AND created_ts >= ? AND created_ts < ?",
            (FINAL_STATE, from_utc.timestamp(), to_utc.timestamp()),
        ).fetchone()
        return int(row[0])

    @_reader
    def count_present_created_between(self, from_utc: datetime, to_utc: datetime) -> int:
        """Count charges (not flagged missing) with createdAt in [from, to]."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT COUNT(*) FROM charges WHERE created_ts >= ? AND created_ts <= ? "
            "AND missing_since IS NULL",
            (from_utc.timestamp(), to_utc.timestamp()),
        ).fetchone()
        return int(row[0])

    @_reader
    def stopped_span(
        self, not_before: datetime | None = None
    ) -> tuple[datetime | None, datetime | None]:
        """Earliest and latest attribution timestamp of finished charges.

        Timestamps before ``not_before`` (implausible values) are ignored.
        """
        assert self._conn is not None
        floor = not_before.timestamp() if not_before is not None else None
        row = self._conn.execute(
            "SELECT MIN(t), MAX(t) FROM (SELECT stopped_ts AS t FROM charges "
            "WHERE stopped_ts IS NOT NULL UNION ALL SELECT COALESCE(started_ts, created_ts) "
            "FROM charges WHERE stopped_ts IS NULL AND state = ?) "
            "WHERE ? IS NULL OR t >= ?",
            (FINAL_STATE, floor, floor),
        ).fetchone()
        def to_dt(value: float | None) -> datetime | None:
            return datetime.fromtimestamp(value, UTC) if value is not None else None

        return to_dt(row[0]), to_dt(row[1])

    @_reader
    def counts(self) -> dict[str, int]:
        """Aggregate counts for diagnostics (no identifiers)."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN consumed_kwh IS NULL THEN 1 ELSE 0 END) AS unknown_energy, "
            "SUM(CASE WHEN consumed_kwh IS NOT NULL AND CAST(consumed_kwh AS REAL) = 0 "
            "THEN 1 ELSE 0 END) AS zero_energy, "
            "SUM(CASE WHEN price IS NULL THEN 1 ELSE 0 END) AS missing_price, "
            "SUM(CASE WHEN currency IS NULL THEN 1 ELSE 0 END) AS missing_currency, "
            "SUM(CASE WHEN currency IS NOT NULL AND currency != 'DKK' THEN 1 ELSE 0 END) "
            "AS other_currency, "
            "SUM(CASE WHEN missing_since IS NOT NULL THEN 1 ELSE 0 END) AS missing_from_api, "
            "SUM(CASE WHEN state IS NULL OR state != ? THEN 1 ELSE 0 END) AS not_final, "
            "SUM(CASE WHEN covered = 0 THEN 1 ELSE 0 END) AS marked_not_covered "
            "FROM charges",
            (FINAL_STATE,),
        ).fetchone()
        result = {key: int(row[key] or 0) for key in row.keys()}
        result["revisions"] = self._conn.execute(
            "SELECT COUNT(*) FROM charge_revisions"
        ).fetchone()[0]
        return result

    @_reader
    def revisions_for(self, charge_ids: Sequence[int]) -> dict[int, int]:
        """Number of stored corrections per charge id."""
        assert self._conn is not None
        if not charge_ids:
            return {}
        placeholders = ",".join("?" for _ in charge_ids)
        rows = self._conn.execute(
            f"SELECT charge_id, COUNT(*) AS n FROM charge_revisions WHERE charge_id IN "
            f"({placeholders}) GROUP BY charge_id",
            tuple(charge_ids),
        ).fetchall()
        return {row["charge_id"]: row["n"] for row in rows}

    @_reader
    def iter_export_rows(
        self, from_utc: datetime | None, to_utc: datetime | None
    ) -> list[StoredCharge]:
        """Charges for CSV export, ordered by attribution time."""
        assert self._conn is not None
        if from_utc is None or to_utc is None:
            rows = self._conn.execute(
                f"SELECT {_CHARGE_COLUMNS} FROM charges "
                "ORDER BY COALESCE(stopped_ts, started_ts, created_ts), charge_id"
            ).fetchall()
            return [_row_to_stored(row) for row in rows]
        return sorted(
            self.month_charges(from_utc, to_utc),
            key=lambda c: (
                (c.record.stopped_at or c.record.started_at or c.record.created_at),
                c.record.charge_id,
            ),
        )

    @_reader
    def hourly_totals(self) -> list[tuple[float, Decimal, Decimal]]:
        """Hourly sums (UTC hour start, kWh, DKK) of stopped charges.

        Only charges with known energy, known price and currency DKK are
        included; this feeds Home Assistant's long-term statistics, which
        cannot represent unknown values.
        """
        assert self._conn is not None
        totals: dict[float, list[Decimal]] = {}
        for row in self._conn.execute(
            "SELECT stopped_ts, consumed_kwh, price, currency FROM charges "
            "WHERE stopped_ts IS NOT NULL ORDER BY stopped_ts"
        ):
            kwh = to_decimal(row["consumed_kwh"])
            price = to_decimal(row["price"])
            if kwh is None or kwh < 0:
                continue
            hour = float(int(row["stopped_ts"] // 3600) * 3600)
            bucket = totals.setdefault(hour, [Decimal(0), Decimal(0)])
            bucket[0] += kwh
            if price is not None and price >= 0 and (row["currency"] or "").upper() == "DKK":
                bucket[1] += price
        return [(hour, values[0], values[1]) for hour, values in sorted(totals.items())]

    @_reader
    def exported_stat_hours(self) -> set[float]:
        """Hours previously written to Home Assistant's long-term statistics."""
        assert self._conn is not None
        return {row[0] for row in self._conn.execute("SELECT hour_ts FROM stat_hours")}

    @_writer
    def set_exported_stat_hours(self, hours: Iterable[float]) -> None:
        """Remember which hours were written to long-term statistics."""
        with self._tx() as conn:
            conn.execute("DELETE FROM stat_hours")
            conn.executemany(
                "INSERT INTO stat_hours (hour_ts) VALUES (?)", [(hour,) for hour in hours]
            )

    # -- windows -----------------------------------------------------------------

    @_reader
    def windows(self) -> dict[str, WindowRow]:
        """All window verification rows."""
        assert self._conn is not None
        return {
            row["window_key"]: WindowRow(
                window_key=row["window_key"],
                from_utc=parse_datetime(row["from_utc"]) or datetime.now(UTC),
                to_utc=parse_datetime(row["to_utc"]) or datetime.now(UTC),
                verified_at=parse_datetime(row["verified_at"]),
                verified_closed=bool(row["verified_closed"]),
                item_count=row["item_count"],
                unreadable_items=row["unreadable_items"],
                unreadable_until=row["unreadable_until"],
                unreadable_from=row["unreadable_from"],
            )
            for row in self._conn.execute("SELECT * FROM windows")
        }

    # -- jobs --------------------------------------------------------------------

    @_writer
    def create_job(
        self,
        kind: str,
        now: datetime,
        *,
        window_key: str | None = None,
        from_utc: datetime | None = None,
        to_utc: datetime | None = None,
        charge_id: int | None = None,
        run_id: str | None = None,
        not_before: datetime | None = None,
    ) -> int:
        """Create a job unless an identical active job exists. Returns its id."""
        with self._tx() as conn:
            row = conn.execute(
                "SELECT job_id FROM jobs WHERE kind = ? AND status IN (?, ?) "
                "AND window_key IS ? AND charge_id IS ? AND run_id IS ?",
                (kind, *ACTIVE_JOB_STATES, window_key, charge_id, run_id),
            ).fetchone()
            if row:
                return int(row["job_id"])
            cur = conn.execute(
                "INSERT INTO jobs (kind, window_key, from_utc, to_utc, charge_id, run_id, "
                "status, not_before, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    window_key,
                    _iso(from_utc),
                    _iso(to_utc),
                    charge_id,
                    run_id,
                    JOB_PENDING,
                    _iso(not_before),
                    _iso(now),
                    _iso(now),
                ),
            )
            return int(cur.lastrowid or 0)

    @_reader
    def get_job(self, job_id: int) -> JobRow | None:
        """Return one job."""
        assert self._conn is not None
        row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    @_reader
    def active_jobs(self, kind: str | None = None) -> list[JobRow]:
        """Pending or running jobs, highest priority first."""
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status IN (?, ?)" + (" AND kind = ?" if kind else ""),
            (*ACTIVE_JOB_STATES, kind) if kind else ACTIVE_JOB_STATES,
        ).fetchall()
        jobs = [_row_to_job(row) for row in rows]
        jobs.sort(key=lambda job: (JOB_PRIORITY.get(job.kind, 99), job.job_id))
        return jobs

    @_reader
    def next_job(self, now: datetime) -> JobRow | None:
        """The next runnable job (respecting not_before), by priority."""
        for job in self.active_jobs():
            if job.not_before is None or job.not_before <= now:
                return job
        return None

    @_reader
    def earliest_not_before(self) -> datetime | None:
        """Earliest time a deferred active job becomes runnable."""
        times = [job.not_before for job in self.active_jobs() if job.not_before]
        return min(times) if times else None

    @_reader
    def job_counts(self) -> dict[str, dict[str, int]]:
        """Counts per kind and status (diagnostics)."""
        assert self._conn is not None
        result: dict[str, dict[str, int]] = {}
        for row in self._conn.execute(
            "SELECT kind, status, COUNT(*) AS n FROM jobs GROUP BY kind, status"
        ):
            result.setdefault(row["kind"], {})[row["status"]] = row["n"]
        return result

    @_reader
    def failed_job_windows(self, kind: str, since: datetime) -> set[str]:
        """Windows whose job of ``kind`` failed at or after ``since``."""
        assert self._conn is not None
        return {
            row["window_key"]
            for row in self._conn.execute(
                "SELECT window_key FROM jobs WHERE kind = ? AND status = ? "
                "AND updated_at >= ? AND window_key IS NOT NULL",
                (kind, JOB_FAILED, _iso(since)),
            )
        }

    @_reader
    def recent_failures(
        self, kind: str, window_key: str | None, since: datetime
    ) -> tuple[int, datetime | None]:
        """Number of failed jobs of ``kind`` for a window since a time, and the latest."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT COUNT(*) AS n, MAX(updated_at) AS last FROM jobs WHERE kind = ? "
            "AND status = ? AND window_key IS ? AND updated_at >= ?",
            (kind, JOB_FAILED, window_key, _iso(since)),
        ).fetchone()
        return int(row["n"]), parse_datetime(row["last"])

    @_reader
    def failed_jobs_in_run(self, run_id: str) -> list[str]:
        """Windows whose job of a full-check run failed."""
        assert self._conn is not None
        return sorted(
            row["window_key"]
            for row in self._conn.execute(
                "SELECT window_key FROM jobs WHERE run_id = ? AND status = ? "
                "AND window_key IS NOT NULL",
                (run_id, JOB_FAILED),
            )
        )

    @_reader
    def staged_count(self, job_id: int) -> int:
        """Number of staged items for a job."""
        assert self._conn is not None
        row = self._conn.execute(
            "SELECT COUNT(*) FROM job_items WHERE job_id = ?", (job_id,)
        ).fetchone()
        return int(row[0])

    @_writer
    def stage_page(
        self,
        job_id: int,
        page: int,
        *,
        total_items: int,
        total_pages: int,
        per_page: int,
        payloads: Sequence[Mapping[str, Any]],
        fetched_at: datetime,
        now: datetime,
    ) -> PageOutcome:
        """Stage one fetched page of a pagination job (atomic, resumable)."""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None or row["status"] not in ACTIVE_JOB_STATES:
                return PageOutcome(PAGE_INCONSISTENT, detail="job_not_active")
            if row["next_page"] != page:
                return PageOutcome(PAGE_INCONSISTENT, detail="unexpected_page")
            if row["expected_total"] is None:
                conn.execute(
                    "UPDATE jobs SET expected_total = ?, expected_pages = ?, per_page = ?, "
                    "started_at = COALESCE(started_at, ?) WHERE job_id = ?",
                    (total_items, total_pages, per_page, _iso(now), job_id),
                )
            elif (
                row["expected_total"] != total_items
                or row["expected_pages"] != total_pages
                or row["per_page"] != per_page
            ):
                return PageOutcome(PAGE_INCONSISTENT, detail="meta_changed")
            fetched_iso = _iso(fetched_at)
            unreadable = 0
            until: str | None = row["unreadable_until"]
            first: str | None = row["unreadable_from"]
            for payload in payloads:
                try:
                    record = parse_charge(payload)
                except InvalidChargeError:
                    # No usable id: it cannot be stored, but it still counts
                    # toward the page and total checks.
                    unreadable += 1
                    until = merge_unreadable_until(until, unreadable_until(payload))
                    first = merge_unreadable_from(first, unreadable_from(payload))
                    continue
                try:
                    conn.execute(
                        "INSERT INTO job_items (job_id, charge_id, page, raw_json, fetched_at) "
                        "VALUES (?,?,?,?,?)",
                        (job_id, record.charge_id, page, dump_json(payload), fetched_iso),
                    )
                except sqlite3.IntegrityError:
                    raise _DuplicateItem(record.charge_id) from None
            next_page = page + 1
            conn.execute(
                "UPDATE jobs SET next_page = ?, status = ?, updated_at = ?, last_error = NULL, "
                "unreadable_items = unreadable_items + ?, unreadable_until = ?, "
                "unreadable_from = ? WHERE job_id = ?",
                (next_page, JOB_RUNNING, _iso(now), unreadable, until, first, job_id),
            )
            staged = conn.execute(
                "SELECT (SELECT COUNT(*) FROM job_items WHERE job_id = ?) + unreadable_items "
                "FROM jobs WHERE job_id = ?",
                (job_id, job_id),
            ).fetchone()[0]
        return PageOutcome(PAGE_OK, done=next_page >= total_pages, staged_total=staged)

    def stage_page_checked(self, job_id: int, page: int, **kwargs: Any) -> PageOutcome:
        """stage_page, turning duplicate ids into a PAGE_DUPLICATE outcome."""
        try:
            return self.stage_page(job_id, page, **kwargs)
        except _DuplicateItem:
            return PageOutcome(PAGE_DUPLICATE, detail="duplicate_id")

    @_writer
    def restart_job(
        self, job_id: int, reason: str, now: datetime, *, max_attempts: int,
        not_before: datetime | None = None,
    ) -> bool:
        """Discard staged pages and start the job again. Returns False if it failed."""
        with self._tx() as conn:
            conn.execute("DELETE FROM job_items WHERE job_id = ?", (job_id,))
            row = conn.execute("SELECT attempts FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return False
            attempts = row["attempts"] + 1
            status = JOB_FAILED if attempts >= max_attempts else JOB_PENDING
            conn.execute(
                "UPDATE jobs SET status = ?, next_page = 0, expected_total = NULL, "
                "expected_pages = NULL, per_page = NULL, attempts = ?, last_error = ?, "
                "not_before = ?, updated_at = ?, started_at = NULL, unreadable_items = 0, "
                "unreadable_until = NULL, unreadable_from = NULL "
                "WHERE job_id = ?",
                (status, attempts, reason, _iso(not_before), _iso(now), job_id),
            )
            return status == JOB_PENDING

    @_writer
    def defer_job(self, job_id: int, error: str, not_before: datetime, now: datetime) -> None:
        """Keep staged pages but retry later (transient error)."""
        with self._tx() as conn:
            conn.execute(
                "UPDATE jobs SET errors = errors + 1, last_error = ?, not_before = ?, "
                "updated_at = ? WHERE job_id = ?",
                (error, _iso(not_before), _iso(now), job_id),
            )

    @_writer
    def finish_job(
        self, job_id: int, now: datetime, *, status: str = JOB_DONE, error: str | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Mark a job done/failed without committing items."""
        with self._tx() as conn:
            conn.execute("DELETE FROM job_items WHERE job_id = ?", (job_id,))
            conn.execute(
                "UPDATE jobs SET status = ?, last_error = ?, updated_at = ? WHERE job_id = ?",
                (status, error, _iso(now), job_id),
            )
            if meta:
                self._set_meta(conn, meta)

    @_writer
    def commit_job(
        self,
        job_id: int,
        now: datetime,
        *,
        windows: Sequence[WindowSpec],
        mark_missing: bool,
        meta: Mapping[str, Any] | None = None,
    ) -> CommitStats:
        """Atomically apply a fully verified pagination job."""
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise ArchiveError("Unknown job")
            job = _row_to_job(row)
            items = [
                (item["raw_json"], parse_datetime(item["fetched_at"]) or now)
                for item in conn.execute(
                    "SELECT raw_json, fetched_at FROM job_items WHERE job_id = ? "
                    "ORDER BY page, charge_id",
                    (job_id,),
                )
            ]
            # With unreadable items, absence cannot be concluded: a stored
            # charge may be among them.
            verified = (
                (job.from_utc, job.to_utc)
                if mark_missing
                and not job.unreadable_items
                and job.from_utc is not None
                and job.to_utc is not None
                else None
            )
            windows = [
                replace(
                    window,
                    unreadable_items=job.unreadable_items,
                    unreadable_until=job.unreadable_until,
                    unreadable_from=job.unreadable_from,
                )
                for window in windows
            ]
            stats = self._commit_items(conn, items, now, verified_range=verified, windows=windows)
            stats.invalid += job.unreadable_items
            conn.execute("DELETE FROM job_items WHERE job_id = ?", (job_id,))
            conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ?, last_error = NULL WHERE job_id = ?",
                (JOB_DONE, _iso(now), job_id),
            )
            if meta:
                self._set_meta(conn, meta)
        return stats

    @_writer
    def cleanup_jobs(self, older_than: datetime, *, keep_run_id: str | None = None) -> int:
        """Delete finished jobs older than a timestamp.

        Jobs of the run ``keep_run_id`` (a full check still in progress) are
        kept: the run's result is read from them when it ends.
        """
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM jobs WHERE status IN (?, ?) AND updated_at < ? "
                "AND (run_id IS NULL OR run_id IS NOT ?)",
                (JOB_DONE, JOB_FAILED, _iso(older_than), keep_run_id),
            )
            return int(cur.rowcount)

    # -- billing settings ----------------------------------------------------------

    def _audit(
        self,
        conn: sqlite3.Connection,
        now: datetime,
        kind: str,
        key: str | None,
        old: Any,
        new: Any,
    ) -> None:
        conn.execute(
            "INSERT INTO settings_audit (changed_at, kind, item_key, old_value, new_value) "
            "VALUES (?,?,?,?,?)",
            (
                _iso(now),
                kind,
                key,
                None if old is None else json.dumps(old, default=str),
                None if new is None else json.dumps(new, default=str),
            ),
        )

    @staticmethod
    def _terms_from_row(row: sqlite3.Row) -> PlanTerms:
        return PlanTerms(
            valid_from=row["valid_from"],
            valid_to=row["valid_to"],
            plan_name=row["plan_name"],
            included_kwh=to_decimal(row["included_kwh"]) or Decimal(0),
            subscription_dkk=to_decimal(row["subscription_dkk"]) or Decimal(0),
            eligibility_confirmed=bool(row["eligibility_confirmed"]),
            monthly_fees_dkk=to_decimal(row["monthly_fees_dkk"]),
            term_id=row["term_id"],
            note=row["note"],
        )

    @_reader
    def list_terms(self) -> list[PlanTerms]:
        """Active subscription terms ordered by start month."""
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM plan_terms WHERE superseded_at IS NULL ORDER BY valid_from, term_id"
        ).fetchall()
        return [self._terms_from_row(row) for row in rows]

    @_writer
    def add_terms(
        self,
        *,
        valid_from: str,
        plan_name: str,
        included_kwh: Decimal,
        subscription_dkk: Decimal,
        eligibility_confirmed: bool,
        now: datetime,
        monthly_fees_dkk: Decimal | None = None,
        note: str | None = None,
    ) -> int:
        """Add terms valid from a whole calendar month.

        Earlier open periods end the month before; a period starting in the
        same month is superseded; the new period ends before the next later
        period (if any). Every change is written to the audit log.
        """
        if not is_valid_month(valid_from):
            raise ValueError("valid_from must be YYYY-MM")
        if included_kwh < 0 or subscription_dkk < 0:
            raise ValueError("negative terms")
        with self._tx() as conn:
            active = [
                self._terms_from_row(row)
                for row in conn.execute(
                    "SELECT * FROM plan_terms WHERE superseded_at IS NULL"
                ).fetchall()
            ]
            previous_month = add_months(valid_from, -1)
            later_starts: list[str] = []
            for term in active:
                if term.valid_from == valid_from:
                    conn.execute(
                        "UPDATE plan_terms SET superseded_at = ? WHERE term_id = ?",
                        (_iso(now), term.term_id),
                    )
                    self._audit(conn, now, "terms_superseded", str(term.term_id),
                                _terms_dict(term), None)
                elif term.valid_from < valid_from and (
                    term.valid_to is None or term.valid_to >= valid_from
                ):
                    conn.execute(
                        "UPDATE plan_terms SET valid_to = ? WHERE term_id = ?",
                        (previous_month, term.term_id),
                    )
                    self._audit(conn, now, "terms_closed", str(term.term_id),
                                {"valid_to": term.valid_to}, {"valid_to": previous_month})
                elif term.valid_from > valid_from:
                    later_starts.append(term.valid_from)
            valid_to = add_months(min(later_starts), -1) if later_starts else None
            cur = conn.execute(
                "INSERT INTO plan_terms (valid_from, valid_to, plan_name, included_kwh, "
                "subscription_dkk, monthly_fees_dkk, eligibility_confirmed, note, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    valid_from,
                    valid_to,
                    plan_name,
                    _dec_text(included_kwh),
                    _dec_text(subscription_dkk),
                    _dec_text(monthly_fees_dkk),
                    int(eligibility_confirmed),
                    note,
                    _iso(now),
                ),
            )
            term_id = int(cur.lastrowid or 0)
            self._audit(
                conn,
                now,
                "terms_added",
                str(term_id),
                None,
                {
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                    "plan_name": plan_name,
                    "included_kwh": _dec_text(included_kwh),
                    "subscription_dkk": _dec_text(subscription_dkk),
                    "monthly_fees_dkk": _dec_text(monthly_fees_dkk),
                    "eligibility_confirmed": eligibility_confirmed,
                },
            )
            return term_id

    @_reader
    def has_terms(self) -> bool:
        """Return True if any terms exist."""
        assert self._conn is not None
        return (
            self._conn.execute(
                "SELECT 1 FROM plan_terms WHERE superseded_at IS NULL LIMIT 1"
            ).fetchone()
            is not None
        )

    @_reader
    def list_surcharges(self) -> dict[str, EnergySurcharge]:
        """Energy surcharge rates by month."""
        assert self._conn is not None
        result: dict[str, EnergySurcharge] = {}
        for row in self._conn.execute("SELECT * FROM energy_surcharges ORDER BY month"):
            rate = to_decimal(row["rate_dkk_per_kwh"])
            if rate is None:
                continue
            result[row["month"]] = EnergySurcharge(
                month=row["month"],
                rate_dkk_per_kwh=rate,
                status=row["status"],
                source=row["source"],
                origin=row["origin"],
            )
        return result

    @_writer
    def set_surcharge(
        self, month: str, rate: Decimal, status: str, source: str | None, now: datetime
    ) -> None:
        """Set the energy surcharge rate for exactly one month (entered by the user)."""
        if not is_valid_month(month):
            raise ValueError("month must be YYYY-MM")
        if rate < 0:
            raise ValueError("rate must not be negative")
        with self._tx() as conn:
            self._put_surcharge(conn, month, rate, status, source, ORIGIN_MANUAL, now)

    def _put_surcharge(
        self,
        conn: sqlite3.Connection,
        month: str,
        rate: Decimal,
        status: str,
        source: str | None,
        origin: str,
        now: datetime,
    ) -> None:
        old = conn.execute(
            "SELECT rate_dkk_per_kwh, status, source, origin FROM energy_surcharges "
            "WHERE month = ?",
            (month,),
        ).fetchone()
        conn.execute(
            "INSERT INTO energy_surcharges (month, rate_dkk_per_kwh, status, source, origin, "
            "updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(month) DO UPDATE SET "
            "rate_dkk_per_kwh = excluded.rate_dkk_per_kwh, status = excluded.status, "
            "source = excluded.source, origin = excluded.origin, "
            "updated_at = excluded.updated_at",
            (month, _dec_text(rate), status, source, origin, _iso(now)),
        )
        self._audit(
            conn,
            now,
            "energy_surcharge",
            month,
            dict(old) if old else None,
            {
                "rate_dkk_per_kwh": _dec_text(rate),
                "status": status,
                "source": source,
                "origin": origin,
            },
        )

    @_writer
    def apply_published_surcharges(
        self, rates: Mapping[str, Decimal], source: str, now: datetime
    ) -> SurchargeImportResult:
        """Store rates published by Norlys, in one transaction.

        A month without a rate, a budget estimate and a rate imported earlier
        take Norlys's rate. A rate the user entered as published is never
        changed; if it differs, it is reported in ``mismatches``. Months that
        are no longer on the page keep their rate.
        """
        for month, rate in rates.items():
            if not is_valid_month(month):
                raise ValueError("month must be YYYY-MM")
            if rate < 0:
                raise ValueError("rate must not be negative")
        changed: list[str] = []
        with self._tx() as conn:
            stored = self._surcharges(conn)
            for month, rate in sorted(rates.items()):
                item = stored.get(month)
                if item is not None:
                    if item.origin == ORIGIN_MANUAL and item.status == RATE_STATUS_PUBLISHED:
                        continue
                    if (
                        item.origin == ORIGIN_NORLYS
                        and item.status == RATE_STATUS_PUBLISHED
                        and item.rate_dkk_per_kwh == rate
                        and item.source == source
                    ):
                        continue
                self._put_surcharge(
                    conn, month, rate, RATE_STATUS_PUBLISHED, source, ORIGIN_NORLYS, now
                )
                changed.append(month)
        return SurchargeImportResult(
            changed=changed, mismatches=surcharge_mismatches(stored, rates)
        )

    def _surcharges(self, conn: sqlite3.Connection) -> dict[str, EnergySurcharge]:
        result: dict[str, EnergySurcharge] = {}
        for row in conn.execute("SELECT * FROM energy_surcharges"):
            rate = to_decimal(row["rate_dkk_per_kwh"])
            if rate is not None:
                result[row["month"]] = EnergySurcharge(
                    month=row["month"],
                    rate_dkk_per_kwh=rate,
                    status=row["status"],
                    source=row["source"],
                    origin=row["origin"],
                )
        return result

    @_writer
    def remove_surcharge(self, month: str, now: datetime) -> bool:
        """Remove a month's surcharge rate (the month becomes unknown again)."""
        with self._tx() as conn:
            old = conn.execute(
                "SELECT rate_dkk_per_kwh, status, source, origin FROM energy_surcharges "
                "WHERE month = ?",
                (month,),
            ).fetchone()
            if old is None:
                return False
            conn.execute("DELETE FROM energy_surcharges WHERE month = ?", (month,))
            self._audit(conn, now, "energy_surcharge", month, dict(old), None)
            return True

    @_reader
    def list_month_extras(self) -> dict[str, MonthExtras]:
        """Manually stated fees and invoice amounts by month."""
        assert self._conn is not None
        return {
            row["month"]: MonthExtras(
                month=row["month"],
                fees_dkk=to_decimal(row["fees_dkk"]),
                invoiced_dkk=to_decimal(row["invoiced_dkk"]),
                invoice_confirmed=bool(row["invoice_confirmed"]),
                note=row["note"],
            )
            for row in self._conn.execute("SELECT * FROM month_extras ORDER BY month")
        }

    @_writer
    def set_month_extras(
        self,
        month: str,
        *,
        fees_dkk: Decimal | None,
        invoiced_dkk: Decimal | None,
        invoice_confirmed: bool,
        note: str | None,
        now: datetime,
    ) -> None:
        """Store separately stated fees and/or an invoiced amount for a month."""
        if not is_valid_month(month):
            raise ValueError("month must be YYYY-MM")
        with self._tx() as conn:
            old = conn.execute(
                "SELECT fees_dkk, invoiced_dkk, invoice_confirmed, note FROM month_extras "
                "WHERE month = ?",
                (month,),
            ).fetchone()
            conn.execute(
                "INSERT INTO month_extras (month, fees_dkk, invoiced_dkk, invoice_confirmed, "
                "note, updated_at) VALUES (?,?,?,?,?,?) ON CONFLICT(month) DO UPDATE SET "
                "fees_dkk = excluded.fees_dkk, invoiced_dkk = excluded.invoiced_dkk, "
                "invoice_confirmed = excluded.invoice_confirmed, note = excluded.note, "
                "updated_at = excluded.updated_at",
                (
                    month,
                    _dec_text(fees_dkk),
                    _dec_text(invoiced_dkk),
                    int(bool(invoice_confirmed and invoiced_dkk is not None)),
                    note,
                    _iso(now),
                ),
            )
            self._audit(
                conn,
                now,
                "month_extras",
                month,
                dict(old) if old else None,
                {
                    "fees_dkk": _dec_text(fees_dkk),
                    "invoiced_dkk": _dec_text(invoiced_dkk),
                    "invoice_confirmed": bool(invoice_confirmed and invoiced_dkk is not None),
                    "note": note,
                },
            )

    @_writer
    def remove_month_extras(self, month: str, now: datetime) -> bool:
        """Remove manually stated fees/invoice for a month."""
        with self._tx() as conn:
            old = conn.execute(
                "SELECT fees_dkk, invoiced_dkk, invoice_confirmed, note FROM month_extras "
                "WHERE month = ?",
                (month,),
            ).fetchone()
            if old is None:
                return False
            conn.execute("DELETE FROM month_extras WHERE month = ?", (month,))
            self._audit(conn, now, "month_extras", month, dict(old), None)
            return True

    @_reader
    def audit_entries(self, limit: int = 50) -> list[AuditEntry]:
        """Most recent billing-settings changes."""
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM settings_audit ORDER BY audit_id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            AuditEntry(
                changed_at=parse_datetime(row["changed_at"]) or datetime.now(UTC),
                kind=row["kind"],
                item_key=row["item_key"],
                old_value=json.loads(row["old_value"]) if row["old_value"] else None,
                new_value=json.loads(row["new_value"]) if row["new_value"] else None,
            )
            for row in rows
        ]


class _DuplicateItem(Exception):
    def __init__(self, charge_id: int) -> None:
        super().__init__(charge_id)
        self.charge_id = charge_id


def _terms_dict(term: PlanTerms) -> dict[str, Any]:
    return {
        "valid_from": term.valid_from,
        "valid_to": term.valid_to,
        "plan_name": term.plan_name,
        "included_kwh": _dec_text(term.included_kwh),
        "subscription_dkk": _dec_text(term.subscription_dkk),
        "monthly_fees_dkk": _dec_text(term.monthly_fees_dkk),
        "eligibility_confirmed": term.eligibility_confirmed,
    }
