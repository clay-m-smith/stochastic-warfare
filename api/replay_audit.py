"""Seven-day host-only audit of stored-frame authorization decisions.

Times are whole UTC Unix seconds from the host wall clock. Live maintenance
also measures elapsed time, without persisting boot or clock history. A new
process cannot reconstruct clock changes while the store was offline.
SQLite secure deletion and its transient rollback journal concern the active
database, not independent backups or offline media.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, ExitStack
import json
import math
from pathlib import Path
import sqlite3
import sys
from threading import Lock
import time
from typing import Literal

from api.private_replay_state import private_store_file, replay_audit_directory


_WEEK = 7 * 24 * 60 * 60
MAX_PRUNE_LEAD_SECONDS = 60
_APPLICATION_ID = 0x52504131  # "RPA1": fixed SQLite format marker, not an event field.
_UNAVAILABLE = "Replay audit unavailable"


class ReplayAuditUnavailable(RuntimeError):
    """No audit outcome confirmed. Safe to report without storage details."""


class ReplayAudit:
    """A lazy, per-installation store (per-instance for ``:memory:``)."""

    def __init__(
        self, database_path: str | Path, *, clock: Callable[[], float] = time.time,
        elapsed_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._directory = replay_audit_directory(database_path)
        self._clock = clock
        self._elapsed_clock = elapsed_clock
        # UTC minus steady time at a committed observation. Process-local;
        # never stored, printed, or associated with individual events.
        self._clock_offset: float | None = None
        self._lock = Lock()
        self._memory: sqlite3.Connection | None = None

    @contextmanager
    def _transaction(
        self, *, create: bool, lead_seconds: int = 0
    ) -> Iterator[tuple[sqlite3.Connection, int] | None]:
        try:
            with self._lock, ExitStack() as stack:
                if self._directory is None:
                    if self._memory is None and create:
                        self._memory = sqlite3.connect(":memory:", check_same_thread=False)
                    db = self._memory
                else:
                    # Recheck owner/modes even when a previous request succeeded.
                    try:
                        path = private_store_file(self._directory, "access.sqlite3", create=create)
                    except FileNotFoundError:
                        if create:
                            raise
                        yield None
                        return
                    db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)))
                if db is None:
                    yield None
                    return
                # No persistent WAL or temp-file copy of the audit. A crash can
                # leave a hot rollback journal until SQLite completes recovery.
                expected = "memory" if self._directory is None else "delete"
                if db.execute("PRAGMA journal_mode").fetchone() != (expected,):
                    raise ReplayAuditUnavailable(_UNAVAILABLE)
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA synchronous=FULL")
                if db.execute("PRAGMA secure_delete=ON").fetchone() != (1,):
                    raise ReplayAuditUnavailable(_UNAVAILABLE)
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    (app_id,) = db.execute("PRAGMA application_id").fetchone()
                    if app_id != _APPLICATION_ID:
                        if app_id != 0 or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                            raise ReplayAuditUnavailable(_UNAVAILABLE)
                        if not create:
                            # A concurrent first writer may have just created the empty file.
                            yield None
                            return
                        db.execute("""CREATE TABLE decisions (
                            time INTEGER NOT NULL CHECK (typeof(time) = 'integer'),
                            decision TEXT NOT NULL CHECK (decision IN ('allow', 'deny'))
                        )""")
                        db.execute("CREATE INDEX decisions_expiry ON decisions(time)")
                        db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                    now, offset = self._expire(db, lead_seconds)
                    yield db, now
                # A failed transaction did not actually purge the old history.
                self._clock_offset = offset
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RuntimeError):
            raise ReplayAuditUnavailable(_UNAVAILABLE) from None

    def _expire(self, db: sqlite3.Connection, lead_seconds: int) -> tuple[int, float]:
        # Sample under the write lock. Never timestamp events with elapsed time.
        steady, wall = self._elapsed_clock(), self._clock()
        now = math.floor(wall)
        offset = wall - steady
        previous = self._clock_offset
        if previous is not None:
            if previous - offset >= 1:
                # A backwards step (including a wall clock that stalled) means
                # old UTC labels no longer establish age on the new timeline.
                # Forget pre-step records rather than retain them a day longer.
                db.execute("DELETE FROM decisions")
            else:
                # Allow subsecond sampling jitter without resetting history,
                # but don't let accumulated drift extend its physical lifetime.
                offset = max(previous, offset)
        cutoff = max(now, math.floor(steady + offset)) - _WEEK + lead_seconds
        db.execute("DELETE FROM decisions WHERE time <= ?", (cutoff,))
        # A corrected host clock must not preserve an arbitrarily future-dated
        # row beyond the maximum window. Both deletes are index range lookups.
        db.execute("DELETE FROM decisions WHERE time > ?", (now,))
        return now, offset

    def record(self, decision: Literal["allow", "deny"]) -> None:
        """Commit exactly one decision, atomically with expiry."""
        if type(decision) is not str or decision not in ("allow", "deny"):
            raise ValueError("Invalid replay decision")
        with self._transaction(create=True) as snapshot:
            if snapshot is None:
                raise ReplayAuditUnavailable(_UNAVAILABLE)
            db, now = snapshot
            if db.execute("INSERT INTO decisions VALUES (?, ?)", (now, decision)).rowcount != 1:
                raise ReplayAuditUnavailable(_UNAVAILABLE)

    def prune(self, *, lead_seconds: int = 0) -> None:
        """Delete events due by the next maintenance sweep. Never create a file.

        Only maintenance may look ahead, by at most one minute. A successful
        sweep covers that window of host wall time, not downtime or stalls.
        Reads and writes always use the exact seven-day cutoff.
        """
        if type(lead_seconds) is not int or not 0 <= lead_seconds <= MAX_PRUNE_LEAD_SECONDS:
            raise ValueError("Invalid audit maintenance lead")
        with self._transaction(create=False, lead_seconds=lead_seconds):
            pass  # Expiry commits with the transaction; no read or new event.

    def read(self) -> list[tuple[int, str]]:
        """Host snapshot, ordered by time then insertion. Reads never extend TTL."""
        with self._transaction(create=False) as snapshot:
            if snapshot is None:
                return []
            db, now = snapshot
            rows = db.execute(
                "SELECT time, decision FROM decisions WHERE time <= ? ORDER BY time, rowid", (now,),
            ).fetchall()
            if any(type(t) is not int or d not in ("allow", "deny") for t, d in rows):
                raise ReplayAuditUnavailable(_UNAVAILABLE)
            return rows

    def close(self) -> None:
        """Dispose the in-memory history. Disk transactions already close their connections."""
        with self._lock:
            if self._memory is not None:
                self._memory.close()
                self._memory = None
                self._clock_offset = None


def main() -> int:
    usage = "Usage: python -m api.replay_audit show"
    args = sys.argv[1:]
    if args in (["--help"], ["-h"]):
        print(usage)
        return 0
    if args != ["show"]:
        print(usage, file=sys.stderr)
        return 2
    from api.config import ApiSettings

    try:
        path = ApiSettings().application_paths().database_path
        if path == Path(":memory:"):
            print("In-memory replay audit is private to its application process.", file=sys.stderr)
            return 1
        for when, decision in ReplayAudit(path).read():
            print(json.dumps({"time": when, "decision": decision}))
    except (OSError, RuntimeError, ValueError):
        print(_UNAVAILABLE, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
