"""Production API frame fp/ap proof for REM-021 Class III/V authority."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.simulation.scenario import load_campaign_scenario_config
from tests.api.frame_reader_fixture import frame_reader_client as frame_reader_client

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

LOGISTICS_SCENARIO = Path("data/scenarios/test_campaign_logistics/scenario.yaml")
BLUE_UNIT = "blue_m1a2_0000"
M829 = "m829a3_apfsds"


async def _wait_for_terminal(client: Any, run_id: str) -> dict[str, Any]:
    for _ in range(200):
        resp = await client.get(f"/api/runs/{run_id}")
        assert resp.status_code == 200
        detail = resp.json()
        if detail["status"] in {"completed", "failed", "cancelled"}:
            return detail
        await asyncio.sleep(0.05)
    pytest.fail(f"Run {run_id} did not reach a terminal state")


def _api_fuel_ammo_config() -> dict[str, Any]:
    config = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(mode="json")
    config["duration_hours"] = 2.0
    config["tick_duration_seconds"] = 60.0
    config.pop("tick_resolution", None)
    config["reinforcements"] = []
    config["victory_conditions"] = []
    config["deployment"] = {"mode": "legacy"}
    config["terrain"]["width_m"] = 40_000
    config["terrain"]["height_m"] = 20_000
    config["calibration_overrides"] = {
        "enable_fuel_consumption": True,
        "enable_ammo_gate": True,
        "hit_probability_modifier": 0.001,
        "visibility_m": 10_000.0,
        "defensive_sides": ["blue", "red"],
    }
    config["sides"][0]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": [1000.0, 10_000.0]},
    ]
    config["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 4, "position": [1800.0, 10_000.0]},
    ]
    config["sides"][0]["depots"] = [
        {
            "depot_id": "blue_depot",
            "position": [500.0, 10_000.0],
            "depot_type": "DEPOT",
            "condition": 1.0,
            "capacity_tons": 500.0,
            "throughput_tons_per_hour": 100.0,
            "initial_inventory": [
                {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 5000.0},
                {"supply_class": "CLASS_V", "item_id": M829, "quantity": 50.0},
            ],
        },
    ]
    config["sides"][1]["depots"] = []
    config["logistics"] = {
        "enabled": True,
        "update_interval_seconds": 300.0,  # Resupply every 5 minutes (5 ticks)
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m1a2",
                "initial_inventory": [
                    {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 400.0},
                    {"supply_class": "CLASS_V", "item_id": M829, "quantity": 2.0},
                ],
                "maximum_inventory": [
                    {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 1000.0},
                    {"supply_class": "CLASS_V", "item_id": M829, "quantity": 10.0},
                ],
                "idle_consumption_per_hour": [
                    {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 60.0},
                ],
            },
            {
                "side": "red",
                "unit_type": "m1a2",
                "initial_inventory": [
                    {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 1000.0},
                ],
                "maximum_inventory": [
                    {"supply_class": "CLASS_III", "item_id": "fuel_diesel", "quantity": 1000.0},
                    {"supply_class": "CLASS_V", "item_id": M829, "quantity": 10.0},
                ],
                "idle_consumption_per_hour": [],
            },
        ],
        "route_templates": [
            {
                "route_id": "blue_supply",
                "side": "blue",
                "depot_id": "blue_depot",
                "unit_types": ["m1a2"],
                "transport_mode": "ROAD",
                "transport_speed_kph": 40.0,
                "capacity_tons_per_hour": 100.0,
                "condition": 1.0,
            },
        ],
    }
    return config


async def test_api_frames_expose_synchronized_class_iii_fuel_and_class_v_ammo_resupply(
    frame_reader_client: Any,
) -> None:
    """GET /api/runs/{id}/frames reflects initial Class III/V fractions, firing burn, and depot resupply."""
    client, grant = frame_reader_client
    create_resp = await client.post(
        "/api/runs/from-config",
        json={
            "config": _api_fuel_ammo_config(),
            "seed": 2109,
            "max_ticks": 12,
        },
    )
    assert create_resp.status_code == 202, create_resp.text
    run_id = create_resp.json()["run_id"]

    detail = await _wait_for_terminal(client, run_id)
    assert detail["status"] == "completed", detail.get("error_message")

    grant(run_id, privileged=True)
    frames_resp = await client.get(f"/api/runs/{run_id}/frames?scope=PRIVILEGED_ENGINE")
    assert frames_resp.status_code == 200
    frames = frames_resp.json()["frames"]
    assert len(frames) >= 6

    blue_by_tick = [
        (f["tick"], next(u for u in f["units"] if u["id"] == BLUE_UNIT))
        for f in frames
    ]
    # Frame 1 (after tick 1) has Class III = 400/1000 = 0.40 and Class V dropped from 0.20 -> 0.10 on first shot!
    _, first = blue_by_tick[0]
    assert first["fuel_pct"] == pytest.approx(0.40)
    assert first["ammo_pct"] == pytest.approx(0.10)

    # Firing drains ammo_pct to 0.00 before the 300s depot delivery boundary,
    # then the 300s delivery replenishes BOTH fuel_pct (> 0.80) and ammo_pct (> 0.20)!
    ammo_values = [u["ammo_pct"] for _, u in blue_by_tick]
    fuel_values = [u["fuel_pct"] for _, u in blue_by_tick]
    assert min(ammo_values) == pytest.approx(0.0)
    assert max(fuel_values) > 0.80
    assert max(ammo_values) > 0.20
