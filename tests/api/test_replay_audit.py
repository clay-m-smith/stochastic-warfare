"""Private host audit controls. Only neutral decisions in disposable state."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from api.replay_audit import ReplayAudit, ReplayAuditUnavailable
from api.replay_identity import ReplayIdentity

pytestmark = pytest.mark.api
_WEEK = 7 * 24 * 60 * 60


def _file(database: Path) -> Path:
    return database.with_name(f".{database.name}.replay-audit") / "access.sqlite3"


def _stored(database: Path) -> list[tuple[int, str]]:
    # Do not let the reader's expiry predicate hide a missed physical delete.
    with closing(sqlite3.connect(_file(database).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT * FROM decisions ORDER BY time, rowid").fetchall()


def _show(database: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SW_API_", "STOCHASTIC_WARFARE_"))}
    env.update(SW_API_DB_PATH=str(database), PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-m", "api.replay_audit", "show"],
        cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True, timeout=15,
    )


def test_restart_prunes_at_cutoff_without_refreshing_or_collapsing_rows(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    start = 2_000_000_000
    now = start + 0.9
    store = ReplayAudit(database, clock=lambda: now)
    store.record("allow")
    store.record("deny")
    store.record("deny")
    now += 1
    store.record("allow")
    store.close()

    path = _file(database)
    assert not database.exists()
    assert path.parent.stat().st_mode & 0o077 == path.stat().st_mode & 0o077 == 0
    assert set(path.parent.iterdir()) == {path}
    with closing(sqlite3.connect(path)) as db:
        assert [row[1] for row in db.execute("PRAGMA table_info(decisions)")] == ["time", "decision"]
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [("decisions",)]

    restarted = ReplayAudit(database, clock=lambda: now)
    expected = [(start, "allow"), (start, "deny"), (start, "deny"), (start + 1, "allow")]
    now = start + _WEEK - 0.01
    assert restarted.read() == expected
    assert _stored(database) == expected
    now = start + _WEEK
    restarted.prune()
    assert _stored(database) == [(start + 1, "allow")]
    assert restarted.read() == [(start + 1, "allow")]
    now += 1
    restarted.record("deny")
    assert _stored(database) == [(now, "deny")]
    assert set(path.parent.iterdir()) == {path}


def test_cli_reads_only_its_installation_and_removes_expired_rows(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    other = tmp_path / "missing" / "other.db"
    now = int(time.time()) - _WEEK - 4
    store = ReplayAudit(database, clock=lambda: now)
    store.record("deny")
    now += 3600
    store.record("allow")
    store.record("deny")
    store.close()
    assert len(_stored(database)) == 3
    result = _show(other)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not other.parent.exists()
    result = _show(database)
    assert result.returncode == 0 and not result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"time": now, "decision": "allow"}, {"time": now, "decision": "deny"},
    ]
    assert _stored(database) == [(now, "allow"), (now, "deny")]
    assert not database.exists()


def test_healthy_maintenance_removes_decisions_due_by_the_next_sweep(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    start = 1_000_000
    now = start
    store = ReplayAudit(database, clock=lambda: now)
    store.record("deny")
    now += 1
    store.record("allow")
    now = start + _WEEK - 60
    store.close()
    restarted = ReplayAudit(database, clock=lambda: now)
    restarted.prune()
    assert restarted.read() == [(start, "deny"), (start + 1, "allow")]
    restarted.record("deny")  # Exact cutoff on ordinary operations.
    restarted.prune(lead_seconds=60)
    assert _stored(database) == [(start + 1, "allow"), (now, "deny")]
    # Even at the next healthy sweep deadline, *before* that sweep and with
    # no CLI (which would itself prune), no already-expired row remains.
    now += 60
    assert all(t > now - _WEEK for t, _ in _stored(database))
    restarted.prune(lead_seconds=60)
    assert _stored(database) == [(now - 60, "deny")]


def test_maintenance_lead_is_bounded_and_cannot_extend_retention(tmp_path: Path) -> None:
    store = ReplayAudit(tmp_path / "neutral.db")
    for invalid in (-1, 61, True, 2.5, "60"):
        with pytest.raises(ValueError, match="^Invalid audit maintenance lead$"):
            store.prune(lead_seconds=invalid)
    assert not list(tmp_path.iterdir())


def test_memory_is_per_instance_thread_safe_and_never_uses_disk(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    store = ReplayAudit(":memory:", clock=lambda: 1000)
    other = ReplayAudit(Path(":memory:"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(store.record, ["allow"] * 24))
    assert store.read() == [(1000, "allow")] * 24
    assert other.read() == []
    store.close()
    store.close()
    assert store.read() == []
    assert not list(tmp_path.iterdir())


def test_two_disk_writers_share_history_but_not_another_installation(tmp_path: Path) -> None:
    database = tmp_path / "shared.db"
    writers = [ReplayAudit(database, clock=lambda: 1000) for _ in range(2)]

    def append(i: int) -> None:
        writers[i % 2].record("allow" if i % 2 else "deny")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(append, range(24)))
    rows = _stored(database)
    assert rows.count((1000, "allow")) == rows.count((1000, "deny")) == 12
    assert writers[0].read() == rows
    other = ReplayAudit(database.with_name("other.db"), clock=lambda: 1000)
    other.record("deny")
    assert other.read() == [(1000, "deny")]
    assert _stored(database) == rows


@pytest.mark.parametrize("operation", ["record", "read"])
def test_backward_wall_clock_cannot_keep_data_outside_window(tmp_path: Path, operation: str) -> None:
    database = tmp_path / "neutral.db"
    now = 2_000_000
    store = ReplayAudit(database, clock=lambda: now)
    store.record("allow")
    now -= 8 * 24 * 60 * 60
    if operation == "record":
        store.record("deny")
        assert _stored(database) == [(now, "deny")]
    else:
        assert store.read() == []
        assert _stored(database) == []


def test_partial_clock_setback_cannot_extend_live_elapsed_age(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    day = _WEEK // 7
    start = int(time.time()) - 6 * day
    wall, elapsed = start, 0
    store = ReplayAudit(database, clock=lambda: wall, elapsed_clock=lambda: elapsed)
    store.record("allow")
    elapsed += 6 * day
    wall += 6 * day
    store.prune(lead_seconds=60)
    assert _stored(database) == [(start, "allow")]
    wall -= day  # Timestamp is STILL five days in the past, not future-dated.
    elapsed += 30
    wall += 30
    store.prune(lead_seconds=60)
    store.record("deny")
    elapsed = 7 * day
    wall = start + 6 * day
    # The healthy sweep already removed the untrustworthy pre-step history.
    assert _stored(database) == [(start + 5 * day + 30, "deny")]
    assert store.read() == _stored(database)
    store.close()
    # The independent CLI sees the same live UTC. The pre-step record would
    # appear only six wall days old, but is already seven elapsed days old.
    result = _show(database)
    assert result.returncode == 0 and not result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        {"time": start + 5 * day + 30, "decision": "deny"}
    ]


def test_subsecond_wall_drift_does_not_extend_elapsed_age(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    start = 2_000_000
    wall, elapsed = float(start), 0
    store = ReplayAudit(database, clock=lambda: wall, elapsed_clock=lambda: elapsed)
    store.record("deny")
    elapsed = 2
    wall = start + 1.75
    assert store.read() == [(start, "deny")]
    elapsed = _WEEK
    wall = start + _WEEK - 0.25
    assert store.read() == []
    assert _stored(database) == []


def test_failed_record_rolls_back_expiry_in_the_same_transaction(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    now = 123
    store = ReplayAudit(database, clock=lambda: now)
    store.record("allow")
    # The lower expiry cutoff fits SQLite INTEGER; the host timestamp doesn't.
    now = 2**63
    with pytest.raises(ReplayAuditUnavailable):
        store.record("deny")
    assert _stored(database) == [(123, "allow")]


def test_invalid_decisions_rejected_before_storage(tmp_path: Path) -> None:
    class Masquerade(str):
        pass

    store = ReplayAudit(tmp_path / "unused.db")
    for value in ("ALLOW", b"deny", None, {"decision": "deny"}, Masquerade("allow")):
        with pytest.raises(ValueError, match="^Invalid replay decision$"):
            store.record(value)
    store.prune()
    assert not list(tmp_path.iterdir())


def test_corrupt_or_exposed_store_fails_closed_without_echo(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    store = ReplayAudit(database)
    store.record("allow")
    path = _file(database)
    path.chmod(0o644)
    for operation in (lambda: store.record("deny"), store.prune, store.read):
        with pytest.raises(ReplayAuditUnavailable, match="^Replay audit unavailable$"):
            operation()
    path.chmod(0o600)
    assert [decision for _, decision in _stored(database)] == ["allow"]
    path.write_bytes(b"invalid disposable fixture")
    with pytest.raises(ReplayAuditUnavailable, match="^Replay audit unavailable$"):
        store.record("deny")
    result = _show(database)
    assert (result.returncode, result.stdout, result.stderr) == (1, "", "Replay audit unavailable\n")
    assert not database.exists()


def test_unrelated_private_database_is_neither_read_nor_adopted(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    path = _file(database)
    path.parent.mkdir(mode=0o700)
    path.touch(mode=0o600)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE other(value TEXT)")
    store = ReplayAudit(database)
    for operation in (store.prune, store.read, lambda: store.record("allow")):
        with pytest.raises(ReplayAuditUnavailable, match="^Replay audit unavailable$"):
            operation()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == [("other",)]


def test_audit_alone_is_not_issuer_state_and_issuer_preserves_audit(tmp_path: Path) -> None:
    database = tmp_path / "neutral.db"
    store = ReplayAudit(database, clock=lambda: 123)
    store.record("deny")
    auth_dir = database.with_name(f".{database.name}.replay-auth")
    assert not auth_dir.exists()
    issuer = ReplayIdentity(database)
    with pytest.raises(FileNotFoundError):
        issuer.revoke_all()
    assert not auth_dir.exists()
    path = _file(database)
    assert set(path.parent.iterdir()) == {path}
    # Use only disposable local credentials; never render them in diagnostics.
    if issuer.redeem(issuer.issue_pairing_code()) is None:
        pytest.fail("Private issuer could not redeem after audit provisioning")
    issuer.revoke_all()
    assert store.read() == [(123, "deny")]
    assert set(path.parent.iterdir()) == {path}
    assert set(auth_dir.iterdir()) == {auth_dir / "identity.sqlite3"}
    assert not database.exists()


def test_unsafe_ancestor_does_not_provision_a_store(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o775)
    store = ReplayAudit(shared / "neutral.db")
    for operation in (store.prune, store.read, lambda: store.record("allow")):
        with pytest.raises(ReplayAuditUnavailable, match="^Replay audit unavailable$"):
            operation()
    assert not list(shared.iterdir())
