"""Stored-frame authorization through isolated HTTP apps and inert filing records."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient, Response

from api.config import ApiSettings
from api.database import Database
from api.frame_read_access import FrameReadAuthority, FrameReadGrant, VerifiedFrameReader
from api.main import create_app
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope as Scope

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

INDEX = "/api/runs/index/frames"
MISSING = "/api/runs/missing/frames"
DESK = FrameReadGrant(run_id="index", scope=Scope.SIDE_FOW, side="Desk")
LIBRARY = FrameReadGrant(run_id="index", scope=Scope.SIDE_FOW, side="Library")
OPERATOR = FrameReadGrant(run_id="index", scope=Scope.PRIVILEGED_ENGINE)


def filing_frame(*, paired: bool = True) -> dict:
    cards = [{"id": "card-1", "side": "Desk"}, {"id": "card-2", "side": "Library"}]
    return {
        "tick": 1,
        "targeting_exposure_schema_version": 118,
        "scope": "PRIVILEGED_ENGINE",
        "units": cards,
        "targeting": [],
        "targeting_outcomes": [],
        "fog_of_war_enabled": paired,
        "side_fow_available": paired,
        "side_fow": {
            card["side"]: {
                "scope": "SIDE_FOW", "viewer_side": card["side"], "units": [card],
                "tracks": [], "targeting": [], "targeting_outcomes": [],
            }
            for card in cards
        } if paired else {},
        "side_fow_associations": {card["side"]: {} for card in cards} if paired else {},
    }


def permits(*grants: FrameReadGrant) -> FrameReadAuthority:
    async def current_reader() -> VerifiedFrameReader:
        return VerifiedFrameReader(subject="filing-clerk", grants=frozenset(grants))

    return current_reader


class CountingArchive:
    """Wrap the production read; no second uncounted read method is available."""

    def __init__(self, db: Database):
        self.db = db
        self.reads: list[str] = []

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        self.reads.append(run_id)
        return await self.db.get_run(run_id)


@pytest_asyncio.fixture
async def archive() -> AsyncIterator[CountingArchive]:
    db = Database(":memory:")
    await db.initialize()
    try:
        await db.create_run("index", "library", "filing", 0, 1)
        await db.update_run_status("index", "completed", frames_json=json.dumps([filing_frame()]))
        yield CountingArchive(db)
    finally:
        await db.close()


@asynccontextmanager
async def filing_client(
    archive: CountingArchive, authority: FrameReadAuthority | None = None,
    *, raise_app_exceptions: bool = True,
) -> AsyncIterator[AsyncClient]:
    settings = ApiSettings(db_path=":memory:")
    app = create_app(settings) if authority is None else create_app(settings, frame_read_authority=authority)
    app.state.db = archive
    transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    async with AsyncClient(transport=transport, base_url="http://filing.test") as client:
        yield client


def assert_no_store(response: Response) -> None:
    assert response.headers.get_list("cache-control") == ["no-store"]


async def no_principal() -> None:
    return None


async def unavailable() -> VerifiedFrameReader:
    raise RuntimeError("filing-directory unavailable")


async def invalid_attestation() -> VerifiedFrameReader:
    # A misconfigured authority cannot turn invalid scope data into privilege.
    grant = FrameReadGrant.model_validate({"run_id": "index", "scope": "unknown"})
    return VerifiedFrameReader(subject="filing-clerk", grants=frozenset({grant}))


async def returns_malformed_reader() -> VerifiedFrameReader:
    # Unlike provider-side validation failure, an object really is returned:
    # model_copy(update=...) does not validate a replacement grant set.
    reader = VerifiedFrameReader(subject="filing-clerk", grants=frozenset({DESK}))
    malformed = LIBRARY.model_copy(update={"scope": "unknown"})
    # The otherwise sufficient Desk grant must not survive a malformed bundle.
    return reader.model_copy(update={"grants": frozenset({DESK, malformed})})


@pytest.mark.parametrize("authority", [None, no_principal, unavailable, invalid_attestation, returns_malformed_reader])
async def test_requires_verified_reader(archive: CountingArchive, authority: FrameReadAuthority | None):
    async with filing_client(archive, authority) as client:
        for url in (INDEX, MISSING):
            result = await client.get(url)
            assert result.status_code == 401
            assert result.json() == {"detail": "Verified frame reader required"}
            assert_no_store(result)
    assert archive.reads == []


@pytest.mark.parametrize(("authority", "params"), [
    (permits(), {}),
    (permits(FrameReadGrant(run_id="ledger", scope=Scope.SIDE_FOW, side="Desk")), {}),
    (permits(DESK), {"scope": "SIDE_FOW", "side": "Library"}),
    (permits(DESK), {"scope": "PRIVILEGED_ENGINE"}),
    (permits(OPERATOR), {}),   # Omission never selects privilege.
    (permits(DESK, LIBRARY, OPERATOR), {}),   # Cannot silently pick a side.
])
async def test_denials_hide_archive_presence(archive: CountingArchive, authority: FrameReadAuthority, params: dict):
    async with filing_client(archive, authority) as client:
        for url in (INDEX, MISSING):
            result = await client.get(url, params=params)
            assert result.status_code == 403
            assert result.json() == {"detail": "Frame read not permitted"}
            assert_no_store(result)
    assert archive.reads == []


@pytest.mark.parametrize("params", [
    {"side": "Desk"}, {"scope": "SIDE_FOW"}, {"scope": "PRIVILEGED_ENGINE", "side": "Desk"},
    {"scope": "SIDE_FOW", "side": " Desk "}, {"scope": "unknown"}, {"start_tick": "-1"},
])
async def test_query_syntax_remains_distinct(archive: CountingArchive, params: dict):
    async with filing_client(archive, permits(DESK)) as client:
        result = await client.get(INDEX, params=params)
        assert result.status_code == 422
        assert_no_store(result)
    assert archive.reads == []


def assert_side_page(page: dict, side: str, card: str) -> None:
    assert (page["scope"], page["viewer_side"], page["total_frames"]) == ("SIDE_FOW", side, 1)
    frame, = page["frames"]
    assert (frame["scope"], frame["viewer_side"], frame["detected"]) == ("SIDE_FOW", side, {side: []})
    assert [unit["id"] for unit in frame["units"]] == [card]
    assert frame["targeting"] == frame["tracks"] == frame["side_targeting"] == []


async def test_per_app_authority_and_implicit_side(archive: CountingArchive):
    async with filing_client(archive, permits(DESK)) as desk, filing_client(archive, permits(LIBRARY)) as library:
        for client, side, card in [(desk, "Desk", "card-1"), (library, "Library", "card-2"), (desk, "Desk", "card-1")]:
            result = await client.get(INDEX)
            assert result.status_code == 200
            assert_side_page(result.json(), side, card)
        filtered = await desk.get(INDEX, params={"start_tick": 2, "end_tick": 3})
        assert filtered.json() == {"frames": [], "scope": "SIDE_FOW", "viewer_side": "Desk", "total_frames": 1}
        assert_no_store(filtered)
    assert archive.reads == ["index"] * 4


async def test_explicit_narrowing_and_exact_archive_privilege(archive: CountingArchive):
    async with filing_client(archive, permits(DESK, LIBRARY, OPERATOR)) as client:
        narrowed = await client.get(INDEX, params={"scope": "SIDE_FOW", "side": "Library"})
        assert narrowed.status_code == 200
        assert_side_page(narrowed.json(), "Library", "card-2")
        request = {"scope": "PRIVILEGED_ENGINE"}
        privileged = await client.get(INDEX, params=request)
        assert privileged.status_code == 200
        assert_no_store(privileged)
        page = privileged.json()
        assert (page["scope"], page["viewer_side"]) == ("PRIVILEGED_ENGINE", None)
        assert [card["id"] for card in page["frames"][0]["units"]] == ["card-1", "card-2"]
        assert (await client.get(MISSING, params=request)).status_code == 403
    assert archive.reads == ["index", "index"]


async def test_authority_is_consulted_on_every_read(archive: CountingArchive):
    # Only the server changes its decision; the public request stays identical.
    current: VerifiedFrameReader | None = VerifiedFrameReader(subject="clerk", grants=frozenset({DESK}))

    async def authority() -> VerifiedFrameReader | None:
        return current

    async with filing_client(archive, authority) as client:
        assert_side_page((await client.get(INDEX)).json(), "Desk", "card-1")
        current = None
        assert (await client.get(INDEX)).status_code == 401
    assert archive.reads == ["index"]


async def test_overlapping_readers_get_only_their_own_uncacheable_page(archive: CountingArchive):
    current = ContextVar[VerifiedFrameReader]("current-filing-reader")
    both_reading = asyncio.Barrier(2)

    async def authority() -> VerifiedFrameReader:
        await both_reading.wait()  # Both requests entered the same authority before either can finish.
        return current.get()

    async with filing_client(archive, authority) as client:
        async def read_as(subject: str, grant: FrameReadGrant) -> Response:
            token = current.set(VerifiedFrameReader(subject=subject, grants=frozenset({grant})))
            try:
                return await client.get(INDEX)
            finally:
                current.reset(token)

        # Bound a deadlocked regression test, not the production authority.
        async with asyncio.timeout(10):
            desk, library = await asyncio.gather(read_as("clerk", DESK), read_as("librarian", LIBRARY))
        for response, side, card in [(desk, "Desk", "card-1"), (library, "Library", "card-2")]:
            assert response.status_code == 200
            assert_no_store(response)
            assert_side_page(response.json(), side, card)
        live = await client.get("/api/health/live")
        assert live.status_code == 200
        assert "cache-control" not in live.headers
    assert archive.reads == ["index", "index"]


async def test_matched_frame_errors_keep_status_and_no_store(archive: CountingArchive):
    missing = FrameReadGrant(run_id="missing", scope=Scope.SIDE_FOW, side="Desk")
    async with filing_client(archive, permits(DESK, missing), raise_app_exceptions=False) as client:
        absent = await client.get(MISSING)
        assert absent.status_code == 404  # An explicitly granted archive is absent.
        assert_no_store(absent)
        await archive.db.close()  # Only this test's disposable in-memory database.
        failed = await client.get(INDEX)
        assert failed.status_code == 500
        assert failed.text == "Internal Server Error"
        assert_no_store(failed)
    assert archive.reads == ["missing", "index"]


@pytest.mark.parametrize("frames", [[], [filing_frame(paired=False)]], ids=["empty-archive", "privileged-only"])
async def test_side_projection_has_no_root_fallback(archive: CountingArchive, frames: list):
    await archive.db.update_run_status("index", "completed", frames_json=json.dumps(frames))
    async with filing_client(archive, permits(DESK, OPERATOR)) as client:
        result = await client.get(INDEX)
        assert result.status_code == 409
        assert_no_store(result)
        assert set(result.json()) == {"detail"}
        assert "card-" not in result.text
    assert archive.reads == ["index"]
