"""Production FastAPI & RunManager exposure proofs for Phase 119 / REM-032 guerrilla concealment."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.morale.state import MoraleState
from tests.api.frame_reader_fixture import frame_reader_client as frame_reader_client
from tests.integration.unconventional.test_guerrilla_concealment_lifecycle import _make_coin_config

pytestmark = pytest.mark.api


async def _wait_for_terminal(client: Any, run_id: str) -> dict[str, Any]:
    for _ in range(240):
        response = await client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200, response.text
        detail = response.json()
        if detail["status"] in {"completed", "failed", "cancelled"}:
            return detail
        await asyncio.sleep(0.025)
    pytest.fail(f"Run {run_id} did not reach a terminal state")


@pytest.mark.asyncio
async def test_api_exposes_concealment_events_privileged_frames_and_hides_from_side_fow(
    frame_reader_client: Any,
) -> None:
    client, grant = frame_reader_client
    cfg = _make_coin_config(
        concealment_enabled=True,
        guerrilla_pos=(5_000.0, 5_000.0),
        blue_pos=(5_000.0, 4_900.0),
        blue_squad_count=3,
        min_concealment_duration_s=60.0,
        max_concealment_duration_s=60.0,
        dispersal_casualty_threshold=0.90,
        enable_fow=True,
        tick_s=5.0,
        operational_s=5.0,
        strategic_s=5.0,
    )
    resp = await client.post(
        "/api/runs/from-config",
        json={
            "config": cfg.model_dump(mode="json"),
            "seed": 42,
            "max_ticks": 10,
        },
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]
    detail = await _wait_for_terminal(client, run_id)
    assert detail["status"] == "completed", detail.get("error_message")

    # 1. Summary sides include non-morale concealed/dispersed accounting
    red_summary = detail["result"]["sides"]["red"]
    assert "concealed" in red_summary
    assert "dispersed" in red_summary
    assert red_summary["concealed"] == 1
    assert red_summary["active"] == 0

    # 2. Recorded GuerrillaConcealedEvent is queryable via /events
    evt_resp = await client.get(
        f"/api/runs/{run_id}/events",
        params={"event_type": "GuerrillaConcealedEvent", "limit": 10},
    )
    assert evt_resp.status_code == 200, evt_resp.text
    evt_payload = evt_resp.json()
    assert evt_payload["total"] == 1
    concealed_event_tick = evt_payload["events"][0]["tick"]
    guerrilla_id = evt_payload["events"][0]["data"]["unit_id"]
    assert evt_payload["events"][0]["source"] == "combat"

    # 3. PRIVILEGED_ENGINE frame shows concealment_state="concealed" with ACTIVE status & STEADY morale
    grant(run_id, privileged=True)
    priv_resp = await client.get(f"/api/runs/{run_id}/frames?scope=PRIVILEGED_ENGINE")
    assert priv_resp.status_code == 200, priv_resp.text
    priv_frames = priv_resp.json()["frames"]
    # Event tick N occurs during step N+1; post-purge frames are strictly after step N+1
    post_frames = [f for f in priv_frames if f["tick"] > concealed_event_tick + 1]
    assert post_frames, "Expected post-concealment replay frames"
    for frame in post_frames:
        g_frame = next(u for u in frame["units"] if u["id"] == guerrilla_id)
        assert g_frame["concealment_state"] == "concealed"
        assert g_frame["status"] == int(UnitStatus.ACTIVE)
        assert g_frame["morale"] == int(MoraleState.STEADY)
        assert guerrilla_id not in frame.get("detected", {}).get("blue", [])

    # 4. SIDE_FOW frame for blue has ZERO tracks / zero enemy leak after concealment
    grant(run_id, side="blue")
    fow_resp = await client.get(f"/api/runs/{run_id}/frames?scope=SIDE_FOW&side=blue")
    assert fow_resp.status_code == 200, fow_resp.text
    fow_frames = [f for f in fow_resp.json()["frames"] if f["tick"] > concealed_event_tick + 1]
    assert fow_frames
    for frame in fow_frames:
        assert frame["tracks"] == [], f"SIDE_FOW leaked concealed track at tick {frame['tick']}"
        assert all(u["side"] == "blue" for u in frame["units"])
