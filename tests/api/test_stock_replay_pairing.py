"""Stock server integration: generated local credentials and synthetic filing records only."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.database import Database
from api.frame_read_access import VerifiedFrameReader
from api.main import create_app
from tests.api.test_frame_read_authority import assert_no_store, filing_frame
from tests.api.test_local_replay_identity import _cli

pytestmark = [pytest.mark.api, pytest.mark.asyncio]
ORIGIN = "http://sw-replay.localhost:8000"
SESSION = "/api/replay-auth/session"
FRAMES = "/api/runs/filing/frames"
OPERATOR = {"scope": "PRIVILEGED_ENGINE"}


@pytest.fixture
def database(tmp_path: Path) -> Path:
    return tmp_path / "filing.sqlite"


@pytest.fixture
def settings(tmp_path: Path, database: Path) -> ApiSettings:
    # Keep SPA fallback active so a missing session endpoint is observable.
    frontend = tmp_path / "dist"
    frontend.mkdir()
    (frontend / "index.html").write_text("<html>filing index</html>", encoding="utf-8")
    return ApiSettings(
        db_path=str(database),
        artifact_dir=str(tmp_path / "artifacts"),
        frontend_dir=str(frontend),
    )


@asynccontextmanager
async def client_for(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with app.router.lifespan_context(app), AsyncClient(
        transport=transport, base_url=ORIGIN, headers={"Origin": ORIGIN},
    ) as client:
        yield client


@asynccontextmanager
async def no_run_db_reads(db: Database) -> AsyncIterator[None]:
    """Observe any access to the real run SQLite connection, not just get_run()."""
    accessed = False

    def observe(_statement: str) -> None:
        nonlocal accessed
        accessed = True

    await db.conn.set_trace_callback(observe)
    try:
        yield
    finally:
        await db.conn.set_trace_callback(None)
    assert not accessed, "A denied request touched archive storage"


async def assert_anonymous(client: AsyncClient, db: Database) -> None:
    async with no_run_db_reads(db):
        status = await client.get(SESSION)
        assert status.status_code == 200 and status.json() == {"authenticated": False}
        assert_no_store(status)
        for path in (FRAMES, "/api/runs/absent/frames"):
            for params in ({}, OPERATOR):
                response = await client.get(path, params=params)
                assert response.status_code == 401
                assert response.json() == {"detail": "Verified frame reader required"}
                assert_no_store(response)


async def pair(client: AsyncClient, database: Path) -> None:
    response = await client.post(SESSION, json={"code": _cli(database, "pair")})
    assert response.status_code == 200
    assert_no_store(response)
    # Only a fresh GET proves the browser's cookie was accepted.
    status = await client.get(SESSION)
    assert status.status_code == 200 and status.json()["authenticated"] is True
    if status.json()["session_tag"] != response.json()["session_tag"]:
        pytest.fail("The reverified session differs from the pairing result")
    assert_no_store(status)


@pytest.mark.parametrize("retire", ["logout", "host-revoke"])
async def test_stock_operator_explicit_read_and_retirement(settings: ApiSettings, database: Path, retire: str) -> None:
    app = create_app(settings)
    private = database.with_name(f".{database.name}.replay-auth")
    async with client_for(app) as client:
        db = app.state.db
        backfile = filing_frame()
        del backfile["targeting_exposure_schema_version"], backfile["fog_of_war_enabled"]
        backfile["tick"] = 7
        for run_id, frame in (
            ("filing", filing_frame()), ("backfile", backfile), ("unsupported", {"tick": 1, "units": []}),
        ):
            await db.create_run(run_id, "catalog", "filing", 0, 1)
            await db.update_run_status(run_id, "completed", frames_json=json.dumps([frame]))
        assert not private.exists()
        await assert_anonymous(client, db)
        assert not private.exists()

        await pair(client, database)
        async with no_run_db_reads(db):
            for params in ({}, {"scope": "SIDE_FOW", "side": "Desk"}):
                denied = await client.get(FRAMES, params=params)
                assert denied.status_code == 403
                assert_no_store(denied)

        # The same local policy permits explicit reads of both current and
        # supported unversioned archives without pre-enumerating either ID.
        for path, tick in ((FRAMES, 1), ("/api/runs/backfile/frames", 7)):
            result = await client.get(path, params=OPERATOR)
            assert result.status_code == 200
            assert_no_store(result)
            page = result.json()
            assert (page["scope"], page["viewer_side"], page["total_frames"]) == ("PRIVILEGED_ENGINE", None, 1)
            assert page["frames"][0]["tick"] == tick
            assert [unit["id"] for unit in page["frames"][0]["units"]] == ["card-1", "card-2"]
        # Unsupported legacy records still fail in the existing decoder after authorization.
        legacy = await client.get("/api/runs/unsupported/frames", params=OPERATOR)
        assert legacy.status_code == 409
        assert "unversioned empty targeting exposure is unsupported" in legacy.json()["detail"]
        assert_no_store(legacy)

        if retire == "logout":
            revoked = await client.delete(SESSION)
            assert revoked.status_code == 204
            assert_no_store(revoked)
        else:
            _cli(database, "revoke-all")  # The client still holds its now-invalid cookie.
        await assert_anonymous(client, db)


async def test_custom_authority_excludes_local_pairing(settings: ApiSettings, database: Path) -> None:
    async def no_grants() -> VerifiedFrameReader:
        return VerifiedFrameReader(subject="filing-clerk", grants=frozenset())

    app = create_app(settings, frame_read_authority=no_grants)
    async with client_for(create_app(settings)) as stock, client_for(app) as custom:
        await pair(stock, database)
        custom.cookies.update(stock.cookies)  # Valid cookie for the exact same installation.
        async with no_run_db_reads(app.state.db):
            for result in (
                await custom.get(SESSION),
                await custom.post(SESSION, json={"code": _cli(database, "pair")}),
                await custom.delete(SESSION),
            ):
                assert result.status_code == 404
                assert result.json() == {"detail": "Local replay sign-in unavailable"}
                assert "set-cookie" not in result.headers
                assert_no_store(result)
            denied = await custom.get(FRAMES, params=OPERATOR)
            assert denied.status_code == 403
            assert denied.json() == {"detail": "Frame read not permitted"}
            assert_no_store(denied)
        assert (await stock.get(SESSION)).json()["authenticated"] is True


async def test_host_transfers_one_side_between_two_live_stock_sessions(settings: ApiSettings, database: Path) -> None:
    app = create_app(settings)
    async with client_for(app) as a, AsyncClient(
        transport=ASGITransport(app=app, client=("127.0.0.1", 12346)), base_url=ORIGIN, headers={"Origin": ORIGIN},
    ) as b:
        db = app.state.db
        for rid in ("filing", "other"):
            await db.create_run(rid, "catalog", "filing", 0, 1)
            await db.update_run_status(rid, "completed", frames_json=json.dumps([filing_frame()]))
        for client, player in [(a, "a"), (b, "b")]:
            code = _cli(database, "pair-player", player)
            assert (await client.post(SESSION, json={"code": code})).status_code == 200
            assert (await client.get(SESSION)).json()["authenticated"]
        _cli(database, "grant", "a", "filing", "Desk")
        _cli(database, "grant", "a", "other", "Library")
        _cli(database, "transfer", "a", "not-provisioned", "filing", "Desk", expected=1,
             error="Provision the receiving player with pair-player first.")
        _cli(database, "revoke-grant", "b", "filing", "Desk", expected=1,
             error="The source player has no grant for that replay and side.")
        async with no_run_db_reads(db):
            for client, rid, sides in ((a, "filing", ["Desk"]), (a, "other", ["Library"]), (b, "filing", [])):
                state = (await client.get(SESSION, params={"run_id": rid})).json()
                assert (state["authenticated"], state["role"], state["sides"]) == (True, "player", sides)
            for client, path, params in (
                (b, FRAMES, {}), (a, FRAMES, OPERATOR), (a, FRAMES, {"scope": "SIDE_FOW", "side": "Library"}),
            ):
                result = await client.get(path, params=params)
                assert result.status_code == 403 and result.json() == {"detail": "Frame read not permitted"}
                assert_no_store(result)
        permitted = await a.get(FRAMES)
        assert permitted.status_code == 200 and permitted.json()["viewer_side"] == "Desk"
        _cli(database, "transfer", "a", "b", "filing", "Desk")
        assert (await a.get(FRAMES)).status_code == 403
        transferred = await b.get(FRAMES)
        assert transferred.status_code == 200 and transferred.content == permitted.content
        assert (await b.get("/api/runs/other/frames")).status_code == 403
        jars = a.cookies, b.cookies

    restarted = create_app(settings)
    async with client_for(restarted) as c:
        c.cookies.update(jars[0])
        assert (await c.get(FRAMES)).status_code == 403
        assert (await c.get("/api/runs/other/frames")).json()["viewer_side"] == "Library"
        c.cookies.clear()
        c.cookies.update(jars[1])
        assert (await c.get(FRAMES)).content == permitted.content
        _cli(database, "revoke-grant", "b", "filing", "Desk")
        assert (await c.get(FRAMES)).status_code == 403
