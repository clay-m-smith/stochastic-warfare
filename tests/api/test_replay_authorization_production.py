"""Production-path replay authorization, audit, legacy-data, and persistence proofs."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.database import Database
from api.frame_read_access import FrameReadGrant, VerifiedFrameReader
from api.main import create_app
from stochastic_warfare.simulation.targeting_exposure import TargetingExposureScope
from tests.api.test_frame_access_audit import _host_decisions
from tests.api.test_frame_read_authority import assert_no_store
from tests.api.test_local_replay_identity import _cli
from tests.api.test_targeting_production import (
    _decision_key,
    _production_fow_config,
    _wait_for_terminal_run,
)

pytestmark = [pytest.mark.api, pytest.mark.asyncio]
_ORIGIN = "http://sw-replay.localhost:8000"
_SESSION = "/api/replay-auth/session"
_PRIVILEGED = {"scope": "PRIVILEGED_ENGINE"}
_posix_store = pytest.mark.skipif(
    os.name != "posix",
    reason="private disk identity and audit stores require POSIX owner/mode checks",
)


@asynccontextmanager
async def _http_client(app: FastAPI, *, port: int = 12345) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app, client=("127.0.0.1", port))
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"Origin": _ORIGIN},
    ) as client:
        yield client


@asynccontextmanager
async def _no_run_db_reads(db: Database) -> AsyncIterator[None]:
    """Fail if any SQLite statement executes on the run archive during a denied call."""
    statements: list[str] = []
    await db.conn.set_trace_callback(statements.append)
    try:
        yield
    finally:
        await db.conn.set_trace_callback(None)
    assert not statements, f"Denied request touched archive storage: {statements!r}"


async def _pair_client(client: AsyncClient, database: Path, player: str | None = None) -> None:
    if player is None:
        code = await asyncio.to_thread(_cli, database, "pair")
    else:
        code = await asyncio.to_thread(_cli, database, "pair-player", player)
    login = await client.post(_SESSION, json={"code": code})
    assert login.status_code == 200
    assert_no_store(login)
    verified = await client.get(_SESSION)
    assert verified.status_code == 200
    assert verified.json()["authenticated"] is True
    assert verified.json()["role"] == ("operator" if player is None else "player")


@_posix_store
async def test_production_fow_run_stock_authorization_audit_and_leak_prevention(
    tmp_path: Path,
) -> None:
    """Real SimulationRuntimeFactory FOW run enforces caller grants, defaults, audit, and zero leaks."""
    database = tmp_path / "production_runs.db"
    settings = ApiSettings(
        db_path=str(database),
        artifact_dir=str(tmp_path / "artifacts"),
    )
    app = create_app(settings)
    expected_audit: list[str] = []

    async with app.router.lifespan_context(app):
        db = app.state.db
        async with (
            _http_client(app, port=12001) as anon,
            _http_client(app, port=12002) as operator,
            _http_client(app, port=12003) as british_player,
            _http_client(app, port=12004) as german_player,
            _http_client(app, port=12005) as outsider,
            _http_client(app, port=12006) as dual_player,
            _http_client(app, port=12007) as phantom_player,
        ):
            # 1. Execute a real production FOW scenario through SimulationRuntimeFactory + RunManager.
            submitted = await operator.post(
                "/api/runs/from-config",
                json={"config": _production_fow_config(), "seed": 115, "max_ticks": 1},
            )
            assert submitted.status_code == 202, submitted.text
            run_id = submitted.json()["run_id"]
            detail = await _wait_for_terminal_run(operator, run_id)
            assert detail["status"] == "completed", detail.get("error_message")
            frames_path = f"/api/runs/{run_id}/frames"
            missing_path = "/api/runs/nonexistent-run/frames"

            # 2. Unauthenticated callers are denied 401 before touching DB, identically for existing & missing runs.
            async with _no_run_db_reads(db):
                for path in (frames_path, missing_path):
                    for params in ({}, {"scope": "SIDE_FOW", "side": "british"}, _PRIVILEGED):
                        resp = await anon.get(path, params=params)
                        assert resp.status_code == 401
                        assert resp.json() == {"detail": "Verified frame reader required"}
                        assert_no_store(resp)
                        expected_audit.append("deny")

            # 3. Provision host-side operator and player accounts + exact side grants.
            await _pair_client(operator, database)
            await _pair_client(british_player, database, "british_cmd")
            await _pair_client(german_player, database, "german_cmd")
            await _pair_client(outsider, database, "outsider")
            await _pair_client(dual_player, database, "dual_cmd")
            await _pair_client(phantom_player, database, "phantom_cmd")
            await asyncio.to_thread(_cli, database, "grant", "british_cmd", run_id, "british")
            await asyncio.to_thread(_cli, database, "grant", "german_cmd", run_id, "german")
            await asyncio.to_thread(_cli, database, "grant", "dual_cmd", run_id, "british")
            await asyncio.to_thread(_cli, database, "grant", "dual_cmd", run_id, "german")
            await asyncio.to_thread(_cli, database, "grant", "phantom_cmd", run_id, "french")

            # 4. Operator omitting scope is denied 403 (omission never escalates) without DB reads.
            async with _no_run_db_reads(db):
                omitted_op = await operator.get(frames_path)
                assert omitted_op.status_code == 403
                assert omitted_op.json() == {"detail": "Frame read not permitted"}
                assert_no_store(omitted_op)
                expected_audit.append("deny")

            # 5. Operator explicit PRIVILEGED_ENGINE succeeds and establishes exact ground-truth secrets.
            priv_resp = await operator.get(frames_path, params=_PRIVILEGED)
            assert priv_resp.status_code == 200, priv_resp.text
            assert_no_store(priv_resp)
            expected_audit.append("allow")
            priv_body = priv_resp.json()
            assert priv_body["scope"] == "PRIVILEGED_ENGINE"
            assert priv_body["viewer_side"] is None
            exact_frame, exact_decision = next(
                (frame, decision)
                for frame in priv_body["frames"]
                for decision in frame["targeting"]
                if decision["shooter_side"] == "british" and decision["target_id"] is not None
            )
            exact_key = _decision_key(exact_decision)
            german_unit_ids = {
                unit["id"]
                for frame in priv_body["frames"]
                for unit in frame["units"]
                if unit["side"] == "german"
            }
            assert german_unit_ids
            hidden_secrets = (
                german_unit_ids
                | {
                    exact_decision["target_id"],
                    exact_decision["weapon_id"],
                    exact_decision["ammunition_id"],
                    exact_decision["contact_sensor_id"],
                    exact_decision["sensing_sensor_id"],
                    exact_decision["fire_control_sensor_id"],
                }
            ) - {None}

            # 6. Single-side player omitting query params derives (SIDE_FOW, "british") safely!
            implicit_brit = await british_player.get(frames_path)
            assert implicit_brit.status_code == 200, implicit_brit.text
            assert_no_store(implicit_brit)
            expected_audit.append("allow")
            brit_body = implicit_brit.json()
            assert (brit_body["scope"], brit_body["viewer_side"]) == ("SIDE_FOW", "british")
            assert brit_body["total_frames"] == priv_body["total_frames"]
            brit_frame = next(f for f in brit_body["frames"] if f["tick"] == exact_frame["tick"])
            assert {u["side"] for u in brit_frame["units"]} == {"british"}
            assert brit_frame["targeting"] == []
            assert brit_frame["targeting_outcomes"] == []
            public_decision = next(
                d for d in brit_frame["side_targeting"] if _decision_key(d) == exact_key
            )
            assert public_decision["target_track_id"] is not None
            assert public_decision["target_track_id"] != exact_decision["target_id"]
            assert public_decision["target_track_id"] in {t["track_id"] for t in brit_frame["tracks"]}
            assert "german" not in implicit_brit.text
            for secret in hidden_secrets:
                assert secret not in implicit_brit.text

            # 7. Explicit narrowing matching the player's grant returns the exact same side projection.
            explicit_brit = await british_player.get(
                frames_path, params={"scope": "SIDE_FOW", "side": "british"},
            )
            assert explicit_brit.status_code == 200
            assert explicit_brit.content == implicit_brit.content
            assert_no_store(explicit_brit)
            expected_audit.append("allow")

            # 8. Cross-side, privilege-escalating, ungranted, and ambiguous multi-side calls deny 403 before DB reads.
            async with _no_run_db_reads(db):
                denied_cases: list[tuple[AsyncClient, str, dict[str, Any]]] = [
                    (british_player, frames_path, {"scope": "SIDE_FOW", "side": "german"}),
                    (british_player, frames_path, _PRIVILEGED),
                    (british_player, missing_path, {}),
                    (german_player, frames_path, {"scope": "SIDE_FOW", "side": "british"}),
                    (german_player, frames_path, _PRIVILEGED),
                    (outsider, frames_path, {}),
                    (outsider, missing_path, {}),
                    (dual_player, frames_path, {}),  # Ambiguous two-side grant never silently picks one.
                    (dual_player, frames_path, {"scope": "SIDE_FOW", "side": "french"}),
                    (dual_player, frames_path, _PRIVILEGED),
                ]
                for client, path, params in denied_cases:
                    resp = await client.get(path, params=params)
                    assert resp.status_code == 403
                    assert resp.json() == {"detail": "Frame read not permitted"}
                    assert_no_store(resp)
                    for secret in hidden_secrets:
                        assert secret not in resp.text
                    expected_audit.append("deny")

            # 9. Multi-side player explicit narrowing succeeds strictly for each granted side.
            for side_name in ("british", "german"):
                narrowed = await dual_player.get(
                    frames_path, params={"scope": "SIDE_FOW", "side": side_name},
                )
                assert narrowed.status_code == 200
                assert_no_store(narrowed)
                expected_audit.append("allow")
                body = narrowed.json()
                assert (body["scope"], body["viewer_side"]) == ("SIDE_FOW", side_name)
                assert all(
                    unit["side"] == side_name
                    for frame in body["frames"]
                    for unit in frame["units"]
                )

            # 10. Player granted a side absent from the run fails closed (409) without leaking roster.
            absent_side = await phantom_player.get(frames_path)
            assert absent_side.status_code == 409
            assert absent_side.json() == {"detail": "Stored SIDE_FOW frame unavailable"}
            assert_no_store(absent_side)
            for leaked in (*hidden_secrets, "british", "german"):
                assert leaked not in absent_side.text
            expected_audit.append("allow")

            saved_british_cookies = british_player.cookies
            saved_operator_cookies = operator.cookies

    # 11. Restart persistence boundary: grants, cookies, and host audit history survive restart.
    assert await asyncio.to_thread(_host_decisions, database) == expected_audit
    restarted = create_app(settings)
    async with restarted.router.lifespan_context(restarted):
        async with _http_client(restarted, port=12010) as client:
            client.cookies.update(saved_british_cookies)
            after_restart = await client.get(frames_path)
            assert after_restart.status_code == 200
            assert after_restart.json()["viewer_side"] == "british"
            expected_audit.append("allow")

            # Revoking the player's grant denies immediately without touching the run archive.
            await asyncio.to_thread(_cli, database, "revoke-grant", "british_cmd", run_id, "british")
            async with _no_run_db_reads(restarted.state.db):
                revoked = await client.get(frames_path)
                assert revoked.status_code == 403
                assert_no_store(revoked)
                expected_audit.append("deny")

            # Global revoke-all invalidates the operator session too without touching the run archive.
            client.cookies.clear()
            client.cookies.update(saved_operator_cookies)
            assert (await client.get(frames_path, params=_PRIVILEGED)).status_code == 200
            expected_audit.append("allow")
            await asyncio.to_thread(_cli, database, "revoke-all")
            async with _no_run_db_reads(restarted.state.db):
                after_revoke_all = await client.get(frames_path, params=_PRIVILEGED)
                assert after_revoke_all.status_code == 401
                assert_no_store(after_revoke_all)
                expected_audit.append("deny")

    assert await asyncio.to_thread(_host_decisions, database) == expected_audit


@_posix_store
async def test_legacy_and_no_fow_frames_enforce_authorization_without_synthesizing_side_views(
    tmp_path: Path,
) -> None:
    """Legacy and no-FOW stored frames enforce auth, audit, and never synthesize SIDE_FOW from ground truth."""
    database = tmp_path / "legacy_runs.db"
    settings = ApiSettings(
        db_path=str(database),
        artifact_dir=str(tmp_path / "artifacts"),
    )
    app = create_app(settings)
    expected_audit: list[str] = []

    async with app.router.lifespan_context(app):
        db = app.state.db
        async with (
            _http_client(app, port=12101) as anon,
            _http_client(app, port=12102) as operator,
            _http_client(app, port=12103) as british_player,
        ):
            # A. Real production run with FOW disabled (privileged-only stored frames).
            no_fow_config = _production_fow_config()
            no_fow_config["calibration_overrides"]["enable_fog_of_war"] = False
            no_fow_submit = await operator.post(
                "/api/runs/from-config",
                json={"config": no_fow_config, "seed": 115, "max_ticks": 1},
            )
            assert no_fow_submit.status_code == 202, no_fow_submit.text
            no_fow_run_id = no_fow_submit.json()["run_id"]
            no_fow_detail = await _wait_for_terminal_run(operator, no_fow_run_id)
            assert no_fow_detail["status"] == "completed", no_fow_detail.get("error_message")

            # B. Real FOW run downgraded to pre-118 paired unversioned topology.
            fow_submit = await operator.post(
                "/api/runs/from-config",
                json={"config": _production_fow_config(), "seed": 115, "max_ticks": 1},
            )
            assert fow_submit.status_code == 202, fow_submit.text
            fow_run_id = fow_submit.json()["run_id"]
            fow_detail = await _wait_for_terminal_run(operator, fow_run_id)
            assert fow_detail["status"] == "completed", fow_detail.get("error_message")
            fow_row = await db.get_run(fow_run_id)
            assert fow_row is not None and fow_row["frames_json"] is not None
            legacy_paired_frames = json.loads(fow_row["frames_json"])
            for frame in legacy_paired_frames:
                frame.pop("targeting_exposure_schema_version", None)
                frame.pop("fog_of_war_enabled", None)
                for decision in frame.get("targeting", []):
                    decision.pop("observer_track_support", None)
            await db.create_run("legacy-paired", "legacy", "<legacy>", 115, 1)
            await db.update_run_status(
                "legacy-paired", "completed", frames_json=json.dumps(legacy_paired_frames),
            )

            # C. Unsupported bare unversioned legacy frame & D. Empty frames archive.
            await db.create_run("legacy-bare", "legacy", "<legacy>", 1, 1)
            await db.update_run_status(
                "legacy-bare",
                "completed",
                frames_json=json.dumps([
                    {"tick": 1, "units": [{"id": "secret-german-unit", "side": "german", "x": 10, "y": 20}]},
                ]),
            )
            await db.create_run("empty-frames", "legacy", "<legacy>", 1, 1)
            await db.update_run_status("empty-frames", "completed", frames_json=json.dumps([]))

            await _pair_client(operator, database)
            await _pair_client(british_player, database, "british_cmd")
            for rid in (no_fow_run_id, "legacy-paired", "legacy-bare", "empty-frames"):
                await asyncio.to_thread(_cli, database, "grant", "british_cmd", rid, "british")

            # Unauthenticated caller is denied 401 before storage on every legacy topology.
            async with _no_run_db_reads(db):
                for rid in (no_fow_run_id, "legacy-paired", "legacy-bare", "empty-frames"):
                    resp = await anon.get(f"/api/runs/{rid}/frames")
                    assert resp.status_code == 401
                    assert_no_store(resp)
                    expected_audit.append("deny")

            # A. Production no-FOW run: operator reads privileged 200; player gets 409 without synthesis or leak.
            op_no_fow = await operator.get(f"/api/runs/{no_fow_run_id}/frames", params=_PRIVILEGED)
            assert op_no_fow.status_code == 200
            expected_audit.append("allow")
            german_ids = {
                u["id"]
                for frame in op_no_fow.json()["frames"]
                for u in frame["units"]
                if u["side"] == "german"
            }
            assert german_ids

            for params in ({}, {"scope": "SIDE_FOW", "side": "british"}):
                player_no_fow = await british_player.get(
                    f"/api/runs/{no_fow_run_id}/frames", params=params,
                )
                assert player_no_fow.status_code == 409
                assert player_no_fow.json() == {"detail": "Stored SIDE_FOW frame unavailable"}
                assert_no_store(player_no_fow)
                assert "german" not in player_no_fow.text
                for gid in german_ids:
                    assert gid not in player_no_fow.text
                expected_audit.append("allow")

            # B. Supported pre-118 paired legacy archive: both operator (re-emitting null support) and player succeed.
            op_paired = await operator.get("/api/runs/legacy-paired/frames", params=_PRIVILEGED)
            assert op_paired.status_code == 200
            assert all(
                d["observer_track_support"] is None
                for frame in op_paired.json()["frames"]
                for d in frame["targeting"]
            )
            expected_audit.append("allow")

            player_paired = await british_player.get("/api/runs/legacy-paired/frames")
            assert player_paired.status_code == 200
            assert player_paired.json()["viewer_side"] == "british"
            assert "german" not in player_paired.text
            for gid in german_ids:
                assert gid not in player_paired.text
            expected_audit.append("allow")

            # C. Unsupported bare legacy frame: player gets opaque 409 with zero unit/side leak; operator gets 409.
            player_bare = await british_player.get("/api/runs/legacy-bare/frames")
            assert player_bare.status_code == 409
            assert player_bare.json() == {"detail": "Stored SIDE_FOW frame unavailable"}
            assert "secret-german-unit" not in player_bare.text
            assert "german" not in player_bare.text
            expected_audit.append("allow")

            op_bare = await operator.get("/api/runs/legacy-bare/frames", params=_PRIVILEGED)
            assert op_bare.status_code == 409
            assert "unversioned empty targeting exposure is unsupported" in op_bare.json()["detail"]
            expected_audit.append("allow")

            # D. Empty archive: player gets 409; operator gets 200 with empty frames list.
            player_empty = await british_player.get("/api/runs/empty-frames/frames")
            assert player_empty.status_code == 409
            assert player_empty.json() == {"detail": "run has no stored SIDE_FOW frame snapshots"}
            expected_audit.append("allow")

            op_empty = await operator.get("/api/runs/empty-frames/frames", params=_PRIVILEGED)
            assert op_empty.status_code == 200
            assert op_empty.json() == {
                "scope": "PRIVILEGED_ENGINE",
                "viewer_side": None,
                "frames": [],
                "total_frames": 0,
            }
            expected_audit.append("allow")

    assert await asyncio.to_thread(_host_decisions, database) == expected_audit


@_posix_store
async def test_channel_smuggling_and_mixed_evaluator_authority_default_side_safe(
    tmp_path: Path,
) -> None:
    """Unsafe transport headers reject valid player cookies; mixed grants still default to SIDE_FOW."""
    database = tmp_path / "mixed_authority.db"
    settings = ApiSettings(
        db_path=str(database),
        artifact_dir=str(tmp_path / "artifacts"),
    )
    stock_app = create_app(settings)
    expected_audit: list[str] = []

    async with stock_app.router.lifespan_context(stock_app):
        db = stock_app.state.db
        async with _http_client(stock_app, port=12201) as client:
            submitted = await client.post(
                "/api/runs/from-config",
                json={"config": _production_fow_config(), "seed": 115, "max_ticks": 1},
            )
            assert submitted.status_code == 202, submitted.text
            run_id = submitted.json()["run_id"]
            detail = await _wait_for_terminal_run(client, run_id)
            assert detail["status"] == "completed", detail.get("error_message")

            await _pair_client(client, database, "british_cmd")
            await asyncio.to_thread(_cli, database, "grant", "british_cmd", run_id, "british")
            frames_path = f"/api/runs/{run_id}/frames"

            # Valid player cookie presented over untrusted/forwarded channel headers fails closed 401 before DB read.
            async with _no_run_db_reads(db):
                for bad_headers in (
                    {"X-Forwarded-For": "127.0.0.1"},
                    {"Origin": "http://untrusted.invalid"},
                    {"Sec-Fetch-Site": "cross-site"},
                ):
                    denied = await client.get(frames_path, headers=bad_headers)
                    assert denied.status_code == 401
                    assert denied.json() == {"detail": "Verified frame reader required"}
                    assert_no_store(denied)
                    expected_audit.append("deny")

            # Clean same-origin request still succeeds.
            allowed = await client.get(frames_path)
            assert allowed.status_code == 200
            assert allowed.json()["viewer_side"] == "british"
            expected_audit.append("allow")

    # Mount a custom evaluator authority on the same persisted production run holding BOTH
    # PRIVILEGED_ENGINE and a sole SIDE_FOW grant: omission must still select SIDE_FOW.
    async def mixed_evaluator() -> VerifiedFrameReader:
        return VerifiedFrameReader(
            subject="evaluator:mixed",
            grants=frozenset({
                FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.PRIVILEGED_ENGINE),
                FrameReadGrant(run_id=run_id, scope=TargetingExposureScope.SIDE_FOW, side="british"),
            }),
        )

    evaluator_app = create_app(settings, frame_read_authority=mixed_evaluator)
    async with evaluator_app.router.lifespan_context(evaluator_app):
        async with _http_client(evaluator_app, port=12202) as evaluator:
            omitted = await evaluator.get(f"/api/runs/{run_id}/frames")
            assert omitted.status_code == 200
            assert (omitted.json()["scope"], omitted.json()["viewer_side"]) == ("SIDE_FOW", "british")
            assert "german" not in omitted.text
            expected_audit.append("allow")

            explicit_priv = await evaluator.get(f"/api/runs/{run_id}/frames", params=_PRIVILEGED)
            assert explicit_priv.status_code == 200
            assert (explicit_priv.json()["scope"], explicit_priv.json()["viewer_side"]) == (
                "PRIVILEGED_ENGINE",
                None,
            )
            assert any(
                u["side"] == "german"
                for frame in explicit_priv.json()["frames"]
                for u in frame["units"]
            )
            expected_audit.append("allow")

            async with _no_run_db_reads(evaluator_app.state.db):
                cross_side = await evaluator.get(
                    f"/api/runs/{run_id}/frames",
                    params={"scope": "SIDE_FOW", "side": "german"},
                )
                assert cross_side.status_code == 403
                assert cross_side.json() == {"detail": "Frame read not permitted"}
                assert_no_store(cross_side)
                expected_audit.append("deny")

    assert await asyncio.to_thread(_host_decisions, database) == expected_audit
