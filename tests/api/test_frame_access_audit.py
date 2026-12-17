"""Stored-frame decisions on disposable apps. No submitted jobs or real archives."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, get_ident

from anyio.to_thread import current_default_thread_limiter
import pytest
from httpx import ASGITransport, AsyncClient

from api import main
from api.config import ApiSettings
from api.frame_read_access import FrameReadGrant, VerifiedFrameReader
from api.replay_audit import ReplayAudit
from api.routers import runs
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope as Scope

pytestmark = [pytest.mark.api, pytest.mark.asyncio]
_FILING = "/api/runs/filing/frames"
_SESSION = "/api/replay-auth/session"
_PRIVILEGED = {"scope": "PRIVILEGED_ENGINE"}
_posix_store = pytest.mark.skipif(os.name != "posix", reason="private disk audit requires POSIX owner/mode checks")


def _host_decisions(database: Path) -> list[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SW_API_", "STOCHASTIC_WARFARE_"))}
    env["SW_API_DB_PATH"] = str(database)
    result = subprocess.run(
        [sys.executable, "-m", "api.replay_audit", "show"],
        env=env, capture_output=True, text=True, timeout=15, cwd=Path(__file__).resolve().parents[2],
    )
    if result.returncode != 0 or result.stderr:
        pytest.fail("Host inspection failed")
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert all(set(row) == {"time", "decision"} and type(row["time"]) is int for row in rows)
    return [row["decision"] for row in rows]


@_posix_store
async def test_stock_route_commits_once_per_decision_not_per_http_status(tmp_path, monkeypatch):
    database = tmp_path / "filing.db"
    app = main.create_app(ApiSettings(db_path=str(database), artifact_dir=str(tmp_path / "artifacts")))
    origin = "http://sw-replay.localhost"
    transport = ASGITransport(app=app, client=("127.0.0.1", 1234))
    loop_thread = get_ident()
    commits = []
    lookups = []
    record = app.state.replay_audit.record
    get_db = runs.get_db

    def observe_commit(decision):
        assert get_ident() != loop_thread
        record(decision)
        commits.append(decision)

    def observe_lookup(request):
        lookups.append(tuple(commits))
        return get_db(request)

    monkeypatch.setattr(app.state.replay_audit, "record", observe_commit)
    monkeypatch.setattr(runs, "get_db", observe_lookup)
    async with app.router.lifespan_context(app), AsyncClient(
        transport=transport, base_url=origin, headers={"Origin": origin},
    ) as client:
        db = app.state.db
        await db.create_run("filing", "library", "filing", 0, 1)
        assert (await client.get("/api/health/live")).status_code == 200
        assert (await client.get("/api/runs/filing")).status_code == 200
        assert (await client.get(_SESSION)).json() == {"authenticated": False}
        sql = []
        await db.conn.set_trace_callback(lambda _: sql.append(True))
        for params in ({"start_tick": "-1"}, {"scope": "SIDE_FOW"}):
            assert (await client.get(_FILING, params=params)).status_code == 422
        assert not commits
        assert (await client.get(_FILING, params=_PRIVILEGED)).status_code == 401
        code = await asyncio.to_thread(app.state.replay_identity.issue_pairing_code)
        assert (await client.post(_SESSION, json={"code": code})).status_code == 200
        assert (await client.get(_SESSION)).json()["authenticated"] is True
        assert (await client.get(_FILING)).status_code == 403
        assert commits == ["deny", "deny"] and not sql and not lookups

        assert (await client.get("/api/runs/absent/frames", params=_PRIVILEGED)).status_code == 404
        assert (await client.get(_FILING, params=_PRIVILEGED)).status_code == 200
        await db.update_run_status("filing", "completed", frames_json="not a page")
        assert (await client.get(_FILING, params=_PRIVILEGED)).status_code == 409
        assert (await client.delete(_SESSION)).status_code == 204

    expected = ["deny", "deny", "allow", "allow", "allow"]
    assert commits == expected
    assert lookups == [tuple(expected[:n]) for n in (3, 4, 5)]
    assert await asyncio.to_thread(_host_decisions, database) == expected


@_posix_store
async def test_failed_audit_never_reads_storage_or_changes_a_denial(tmp_path, monkeypatch, caplog):
    current = None

    async def authority():
        return current

    database = tmp_path / "private-filing.db"
    app = main.create_app(
        ApiSettings(db_path=str(database), artifact_dir=str(tmp_path / "artifacts")),
        frame_read_authority=authority,
    )
    audit = app.state.replay_audit
    record = audit.record
    await asyncio.to_thread(record, "deny")
    # Mark only our fixture file unsafe (no read/write permission for others).
    audit_file = database.with_name(f".{database.name}.replay-audit") / "access.sqlite3"
    audit_file.chmod(0o610)
    attempts = []

    def observe(decision):
        attempts.append(decision)
        record(decision)

    monkeypatch.setattr(audit, "record", observe)
    get_db = runs.get_db
    monkeypatch.setattr(runs, "get_db", lambda _: pytest.fail("Rejected request reached archive accessor"))
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test",
    ) as client:
        sql = []
        await app.state.db.conn.set_trace_callback(lambda _: sql.append(True))
        assert (await client.get("/api/health/live")).status_code == 200
        unauthenticated = await client.get(_FILING, params=_PRIVILEGED)
        current = VerifiedFrameReader(subject="clerk", grants=frozenset())
        denied = await client.get(_FILING, params=_PRIVILEGED)
        current = VerifiedFrameReader(
            subject="clerk", grants=frozenset({FrameReadGrant(run_id="filing", scope=Scope.PRIVILEGED_ENGINE)}),
        )
        unavailable = await client.get(_FILING, params=_PRIVILEGED)
        assert attempts == ["deny", "deny", "allow"]
        assert not sql
        assert [r.status_code for r in (unauthenticated, denied, unavailable)] == [401, 403, 503]
        assert [r.json() for r in (unauthenticated, denied, unavailable)] == [
            {"detail": "Verified frame reader required"}, {"detail": "Frame read not permitted"},
            {"detail": "Protected frame read unavailable"},
        ]
        assert all(r.headers.get_list("cache-control") == ["no-store"] for r in (unauthenticated, denied, unavailable))
        # Repairing the private store restores ONLY an explicitly granted read.
        audit_file.chmod(0o600)
        monkeypatch.setattr(runs, "get_db", get_db)
        assert (await client.get(_FILING, params=_PRIVILEGED)).status_code == 404
    assert await asyncio.to_thread(_host_decisions, database) == ["deny", "allow"]
    assert str(audit_file) not in caplog.text


async def test_memory_audit_is_per_app_even_without_lifespan(tmp_path):
    settings = ApiSettings(db_path=":memory:", artifact_dir=str(tmp_path))
    app, other = main.create_app(settings), main.create_app(settings)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(_FILING)).status_code == 401
        rows = await asyncio.to_thread(app.state.replay_audit.read)
        assert [decision for _, decision in rows] == ["deny"]
        assert not await asyncio.to_thread(other.state.replay_audit.read)
        assert not list(tmp_path.iterdir())
    finally:
        for instance in (app, other):
            await asyncio.to_thread(instance.state.replay_audit.close)


@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_cancellation_after_decision_waits_for_one_commit(tmp_path, decision, monkeypatch):
    decided = asyncio.Event()
    grant = FrameReadGrant(run_id="filing", scope=Scope.PRIVILEGED_ENGINE)
    reader = VerifiedFrameReader(subject="clerk", grants=frozenset({grant})) if decision == "allow" else None

    async def authority():
        decided.set()
        return reader

    app = main.create_app(ApiSettings(db_path=":memory:", artifact_dir=str(tmp_path)), frame_read_authority=authority)
    monkeypatch.setattr(runs, "get_db", lambda _: pytest.fail("Cancelled request read the archive"))
    limiter = current_default_thread_limiter()
    old_tokens = limiter.total_tokens
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with asyncio.timeout(5):
                limiter.total_tokens = 1
                async with limiter:
                    request = asyncio.create_task(client.get(_FILING, params=_PRIVILEGED))
                    await decided.wait()  # No suspension between authority return and audit dispatch.
                    for _ in range(3):
                        request.cancel()
                        await asyncio.sleep(0)
                    finished_without_token = request.done()
                with pytest.raises(asyncio.CancelledError):
                    await request
                rows = await asyncio.to_thread(app.state.replay_audit.read)
                assert [verdict for _, verdict in rows] == [decision]
                assert not finished_without_token
    finally:
        limiter.total_tokens = old_tokens
        await asyncio.to_thread(app.state.replay_audit.close)


@_posix_store
@pytest.mark.parametrize("cancellations", [0, 3], ids=["shutdown", "repeatedly-cancelled-shutdown"])
async def test_idle_pruner_is_joined_before_store_close(tmp_path, monkeypatch, cancellations):
    database = tmp_path / "filing.db"
    first = now = 1_800_000_000
    app = main.create_app(ApiSettings(db_path=str(database), artifact_dir=str(tmp_path / "artifacts")))
    audit = ReplayAudit(database, clock=lambda: now)
    app.state.replay_audit = audit
    await asyncio.to_thread(audit.record, "deny")
    now += 90
    await asyncio.to_thread(audit.record, "allow")
    now += 1
    await asyncio.to_thread(audit.record, "deny")
    audit_file = database.with_name(f".{database.name}.replay-audit") / "access.sqlite3"

    def row_count() -> int:
        # An independent, read-only observer. The public CLI itself prunes, so
        # using it here would conceal a broken startup or idle service.
        with closing(sqlite3.connect(audit_file.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]

    assert await asyncio.to_thread(row_count) == 3
    # At startup the first row is overdue, the second expires in exactly 60s,
    # and the third is outside the proactive window by just one second.
    now = first + 7 * 86400 + 30
    last_deadline = now + 61
    cadence = main._AUDIT_PRUNE_INTERVAL_SECONDS
    assert 0 < cadence < 60
    prune, close = audit.prune, audit.close
    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    pruning = asyncio.Event()
    finish_prune = Event()
    calls = []

    def observed_prune(*, lead_seconds=0):
        assert get_ident() != loop_thread
        if calls:
            loop.call_soon_threadsafe(pruning.set)
            assert finish_prune.wait(timeout=5)
        prune(lead_seconds=lead_seconds)
        calls.append("prune")

    def observed_close():
        assert get_ident() != loop_thread
        close()
        calls.append("close")

    worker = main._prune_while_running

    async def observed_worker(*args):
        try:
            await worker(*args)
        finally:
            calls.append("worker-exit")

    monkeypatch.setattr(main, "_prune_while_running", observed_worker)
    monkeypatch.setattr(audit, "prune", observed_prune)
    monkeypatch.setattr(audit, "close", observed_close)
    monkeypatch.setattr(main, "_AUDIT_PRUNE_INTERVAL_SECONDS", 0.01)
    shutting_down = asyncio.Event()
    stopped_serving = asyncio.Event()

    async def serve_idle():
        nonlocal now
        async with app.router.lifespan_context(app):
            assert calls == ["prune"]  # Initial cleanup finished before serving.
            assert await asyncio.to_thread(row_count) == 1
            now += cadence  # The remaining row will expire between healthy sweeps.
            await shutting_down.wait()
            stopped_serving.set()

    server = asyncio.create_task(serve_idle())
    try:
        async with asyncio.timeout(5):
            await pruning.wait()  # No status, frame, or CLI reads to drive cleanup.
            shutting_down.set()
            await stopped_serving.wait()
            assert calls == ["prune"]
            for _ in range(cancellations):
                server.cancel()
                await asyncio.sleep(0)  # Deliver cancellation while the prune is still in the thread.
    finally:
        finish_prune.set()
        shutting_down.set()
        if cancellations and server.cancelling():
            with pytest.raises(asyncio.CancelledError):
                await server
        else:
            await server
    assert calls == ["prune", "prune", "worker-exit", "close"]
    assert now < last_deadline  # Physical removal happened before seven days.
    assert await asyncio.to_thread(row_count) == 0
    now = last_deadline
    assert await asyncio.to_thread(row_count) == 0
