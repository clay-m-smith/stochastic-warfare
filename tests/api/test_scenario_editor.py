"""Tests for scenario editor endpoints — validate and from-config."""

from __future__ import annotations

import asyncio
import tempfile
import time
from typing import Any

import pytest

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

_RUN_POLL_INTERVAL_S = 0.01
_RUN_POLL_TIMEOUT_S = 10.0
_RUN_PENDING_STATUSES = frozenset({"pending", "running"})
_RUN_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


async def _wait_for_terminal_run(
    client,
    run_id: str,
    *,
    timeout_s: float = _RUN_POLL_TIMEOUT_S,
) -> dict[str, Any]:
    """Poll a run endpoint until it reports a terminal lifecycle status."""
    endpoint = f"/api/runs/{run_id}"
    started_at = time.monotonic()
    deadline = started_at + timeout_s
    attempts = 0

    while True:
        response = await client.get(endpoint)
        attempts += 1
        if response.status_code != 200:
            pytest.fail(
                f"run {run_id!r} status poll returned HTTP "
                f"{response.status_code} on attempt {attempts}: {response.text!r}",
            )

        payload = response.json()
        status = payload.get("status")
        if status in _RUN_TERMINAL_STATUSES:
            return payload
        if status not in _RUN_PENDING_STATUSES:
            pytest.fail(
                f"run {run_id!r} status poll returned unexpected status {status!r} on attempt {attempts}: {payload!r}",
            )

        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0:
            elapsed_s = time.monotonic() - started_at
            pytest.fail(
                f"run {run_id!r} did not reach a terminal state within "
                f"{timeout_s:.1f}s after {attempts} polls "
                f"(elapsed={elapsed_s:.3f}s, last_status={status!r}, "
                f"last_payload={payload!r})",
            )
        await asyncio.sleep(min(_RUN_POLL_INTERVAL_S, remaining_s))


# --- Minimal valid config for CampaignScenarioConfig ---


def _minimal_config() -> dict:
    return {
        "name": "Test Custom",
        "date": "2025-01-01",
        "duration_hours": 4.0,
        "terrain": {
            "width_m": 5000,
            "height_m": 5000,
            "cell_size_m": 100,
        },
        "sides": [
            {
                "side": "blue",
                "units": [{"unit_type": "m1a2", "count": 2}],
            },
            {
                "side": "red",
                "units": [{"unit_type": "t72m", "count": 2}],
            },
        ],
    }


# --- Validate endpoint ---


async def test_validate_valid_config(client):
    cfg = _minimal_config()
    resp = await client.post("/api/scenarios/validate", json={"config": cfg})
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["errors"] == []


async def test_validate_missing_required_fields(client):
    resp = await client.post("/api/scenarios/validate", json={"config": {}})
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is False
    assert len(data["errors"]) > 0


async def test_validate_bad_duration(client):
    cfg = _minimal_config()
    cfg["duration_hours"] = -1
    resp = await client.post("/api/scenarios/validate", json={"config": cfg})
    data = resp.json()
    assert data["valid"] is False
    assert any("duration" in e.lower() for e in data["errors"])


async def test_validate_one_side_fails(client):
    cfg = _minimal_config()
    cfg["sides"] = [cfg["sides"][0]]
    resp = await client.post("/api/scenarios/validate", json={"config": cfg})
    data = resp.json()
    assert data["valid"] is False
    assert any("2 sides" in e for e in data["errors"])


async def test_validate_missing_terrain(client):
    cfg = _minimal_config()
    del cfg["terrain"]
    resp = await client.post("/api/scenarios/validate", json={"config": cfg})
    data = resp.json()
    assert data["valid"] is False


async def test_validate_bad_type(client):
    invalid_configs = []
    bad_duration = _minimal_config()
    bad_duration["duration_hours"] = "not_a_number"
    invalid_configs.append(bad_duration)

    for bad_width in (True, "5000"):
        config = _minimal_config()
        config["terrain"]["width_m"] = bad_width
        invalid_configs.append(config)

    unknown_nested = _minimal_config()
    unknown_nested["terrain"]["phase112_typo"] = "must reject"
    invalid_configs.append(unknown_nested)

    for config in invalid_configs:
        resp = await client.post(
            "/api/scenarios/validate",
            json={"config": config},
        )
        data = resp.json()
        assert data["valid"] is False


async def test_validate_with_optional_configs(client):
    cfg = _minimal_config()
    cfg["ew_config"] = {"enable_ew": True}
    cfg["cbrn_config"] = {"enable_cbrn": True}
    resp = await client.post("/api/scenarios/validate", json={"config": cfg})
    data = resp.json()
    assert data["valid"] is True


@pytest.mark.parametrize(
    "school_config",
    [
        {"enable_schools": True},
        {"enable_schools": False},
        {"blue_school": "maneuverist", "red_school": "attrition"},
        {"blue": "maneuverist", "red": "attrition"},
    ],
)
async def test_school_proxy_configs_fail_validation_and_submission(
    client,
    school_config,
):
    cfg = _minimal_config()
    cfg["school_config"] = school_config

    validation = await client.post(
        "/api/scenarios/validate",
        json={"config": cfg},
    )
    assert validation.status_code == 200
    assert validation.json()["valid"] is False

    submission = await client.post(
        "/api/runs/from-config",
        json={"config": cfg, "seed": 1, "max_ticks": 1},
    )
    assert submission.status_code == 422


# --- From-config endpoint ---


async def test_from_config_accepts_valid(client, monkeypatch):
    cfg = _minimal_config()
    monkeypatch.setattr(
        tempfile,
        "mkdtemp",
        lambda *args, **kwargs: pytest.fail(
            "inline production runs must not create a temporary scenario",
        ),
    )
    resp = await client.post("/api/runs/from-config", json={"config": cfg, "seed": 1, "max_ticks": 10})
    assert resp.status_code == 202
    data = resp.json()
    assert "run_id" in data
    assert data["status"] == "pending"

    payload = await _wait_for_terminal_run(client, data["run_id"])
    assert payload["status"] == "completed", payload
    assert payload["scenario_path"] == "<inline-config>"
    assert payload["config_overrides"] == {}
    assert payload["result"]["authored_roster"] == [
        ["blue", 2],
        ["red", 2],
    ]
    assert payload["result"]["loaded_roster"] == [
        ["blue", 2],
        ["red", 2],
    ]


async def test_from_config_preserves_exact_school_and_side_commander_assignments(
    client,
):
    cfg = _minimal_config()
    cfg["sides"][0]["commander_profile"] = "joint_campaign"
    cfg["sides"][1]["commander_profile"] = "aggressive_armor"
    cfg["school_config"] = {
        "unit_assignments": {
            "blue_m1a2_0000": "maneuverist",
            "blue_m1a2_0001": "maneuverist",
            "red_t72m_0000": "attrition",
            "red_t72m_0001": "attrition",
        },
    }

    response = await client.post(
        "/api/runs/from-config",
        json={"config": cfg, "seed": 117, "max_ticks": 1},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]

    payload = await _wait_for_terminal_run(client, run_id)
    assert payload["status"] == "completed", payload
    assignments = payload["result"]["provenance"]["initial_unit_assignments"]
    assert len(assignments) == 4
    assert {
        (
            assignment["side"],
            assignment["commander_profile_id"],
            assignment["doctrine_school_id"],
        )
        for assignment in assignments
    } == {
        ("blue", "joint_campaign", "maneuverist"),
        ("red", "aggressive_armor", "attrition"),
    }


async def test_from_config_rejects_invalid(client):
    resp = await client.post("/api/runs/from-config", json={"config": {}, "seed": 1})
    assert resp.status_code == 422

    invalid_payloads = [
        {"config": _minimal_config(), "seed": True},
        {"config": _minimal_config(), "max_ticks": True},
        {"config": _minimal_config(), "seed": 1 << 63},
        {
            "config": {
                **_minimal_config(),
                "unknown_top_level": "must not be discarded",
            },
        },
        {
            "config": {
                **_minimal_config(),
                "calibration_overrides": {"advance_speed": 5.0},
            },
        },
        {
            "config": {
                **_minimal_config(),
                "terrain": {
                    **_minimal_config()["terrain"],
                    "phase112_typo": "must not be discarded",
                },
            },
        },
        {
            "config": {
                **_minimal_config(),
                "terrain": {
                    **_minimal_config()["terrain"],
                    "width_m": True,
                },
            },
        },
        {
            "config": {
                **_minimal_config(),
                "terrain": {
                    **_minimal_config()["terrain"],
                    "width_m": "5000",
                },
            },
        },
        {
            "config": _minimal_config(),
            "max_tikcs": 5,
        },
    ]
    for payload in invalid_payloads:
        rejected = await client.post(
            "/api/runs/from-config",
            json=payload,
        )
        assert rejected.status_code == 422, rejected.text


async def test_from_config_missing_config_field(client):
    resp = await client.post("/api/runs/from-config", json={"seed": 1})
    assert resp.status_code == 422


async def test_public_scenario_config_validates_and_runs_without_claim_metadata(
    client,
) -> None:
    scenario = await client.get("/api/scenarios/73_easting")
    assert scenario.status_code == 200
    config = scenario.json()["config"]
    assert "documented_outcomes" not in config
    assert "sources" not in config
    assert "blue_forces" in config

    validation = await client.post(
        "/api/scenarios/validate",
        json={"config": config},
    )
    assert validation.status_code == 200
    assert validation.json() == {"valid": True, "errors": []}

    submitted = await client.post(
        "/api/runs/from-config",
        json={
            "config": config,
            "seed": 112,
            "max_ticks": 1,
        },
    )
    assert submitted.status_code == 202, submitted.text


async def test_from_config_custom_seed(client):
    cfg = _minimal_config()
    resp = await client.post("/api/runs/from-config", json={"config": cfg, "seed": 99, "max_ticks": 5})
    assert resp.status_code == 202
    data = resp.json()
    assert "run_id" in data


async def test_from_config_default_params(client):
    cfg = _minimal_config()
    resp = await client.post("/api/runs/from-config", json={"config": cfg})
    assert resp.status_code == 202


async def test_from_config_run_appears_in_list(client):
    cfg = _minimal_config()
    resp = await client.post("/api/runs/from-config", json={"config": cfg, "max_ticks": 5})
    run_id = resp.json()["run_id"]
    resp2 = await client.get(f"/api/runs/{run_id}")
    assert resp2.status_code == 200
    data = resp2.json()
    assert data["scenario_name"] == "Test Custom"


async def test_editor_space_config_uses_catalog_ids_and_passes_production_loader(client):
    # Query the public Space catalog first, exactly as the editor does.
    catalog_resp = await client.get("/api/meta/space-catalog")
    assert catalog_resp.status_code == 200
    catalog = catalog_resp.json()
    blue_imint = next(
        c for c in catalog["constellations"]
        if c["side"] == "blue" and c["supports_imint_fusion"]
    )
    red_constellation = next(
        c for c in catalog["constellations"]
        if c["side"] == "red"
    )

    cfg = _minimal_config()
    cfg["space_config"] = {
        "enable_space": True,
        "constellation_ids": [blue_imint["constellation_id"], red_constellation["constellation_id"]],
        "imint_fusion_constellation_ids": [blue_imint["constellation_id"]],
    }
    # IMINT fusion requires calibration_overrides.enable_space_effects=true.
    missing_flag = await client.post("/api/scenarios/validate", json={"config": cfg})
    assert missing_flag.status_code == 200
    assert missing_flag.json()["valid"] is False
    assert any("enable_space_effects" in err for err in missing_flag.json()["errors"])

    cfg["calibration_overrides"] = {"enable_space_effects": True}
    validation = await client.post("/api/scenarios/validate", json={"config": cfg})
    assert validation.status_code == 200
    assert validation.json() == {"valid": True, "errors": []}

    run_resp = await client.post("/api/runs/from-config", json={"config": cfg, "seed": 136, "max_ticks": 2})
    assert run_resp.status_code == 202, run_resp.text
    payload = await _wait_for_terminal_run(client, run_resp.json()["run_id"])
    assert payload["status"] == "completed", payload

    # Valid editor-shaped KKV ASAT schedule using catalog weapon + reachable opposing satellite_ids[0].
    kkv_weapon = next(
        w
        for w in catalog["asat_weapons"]
        if w["production_supported"]
        and blue_imint["max_altitude_km"] >= w["min_altitude_km"]
        and blue_imint["min_altitude_km"] <= w["max_altitude_km"]
    )
    asat_cfg = _minimal_config()
    asat_cfg["calibration_overrides"] = {"enable_space_effects": True}
    asat_cfg["space_config"] = {
        "enable_space": True,
        "constellation_ids": [blue_imint["constellation_id"], red_constellation["constellation_id"]],
        "imint_fusion_constellation_ids": [blue_imint["constellation_id"]],
        "enable_asat": True,
        "asat_assets": [
            {
                "asset_id": f"red_{kkv_weapon['weapon_id']}_1",
                "weapon_id": kkv_weapon["weapon_id"],
                "side": "red",
                "rounds_available": 1,
            },
        ],
        "asat_orders": [
            {
                "order_id": "asat_order_1",
                "asset_id": f"red_{kkv_weapon['weapon_id']}_1",
                "target_satellite_id": blue_imint["satellite_ids"][0],
                "execute_at_s": 60.0,
            },
        ],
    }
    asat_val = await client.post("/api/scenarios/validate", json={"config": asat_cfg})
    assert asat_val.status_code == 200
    assert asat_val.json() == {"valid": True, "errors": []}
    asat_run = await client.post("/api/runs/from-config", json={"config": asat_cfg, "seed": 136, "max_ticks": 3})
    assert asat_run.status_code == 202, asat_run.text
    asat_payload = await _wait_for_terminal_run(client, asat_run.json()["run_id"])
    assert asat_payload["status"] == "completed", asat_payload

    # Negative control 1: ASAT asset owned by an absent side fails validate and 422s from-config.
    bad_asat_cfg = _minimal_config()
    bad_asat_cfg["space_config"] = {
        "enable_space": True,
        "constellation_ids": [blue_imint["constellation_id"]],
        "asat_assets": [
            {
                "asset_id": "a1",
                "weapon_id": "sm3_block_iia",
                "side": "nonexistent_side",
                "rounds_available": 1,
            },
        ],
    }
    bad_asat_val = await client.post("/api/scenarios/validate", json={"config": bad_asat_cfg})
    assert bad_asat_val.json()["valid"] is False
    bad_asat_run = await client.post("/api/runs/from-config", json={"config": bad_asat_cfg, "seed": 136, "max_ticks": 1})
    assert bad_asat_run.status_code == 422

    # Negative control 2: constellation owned by a side absent from scenario is rejected by SpaceCatalog.resolve.
    from pathlib import Path
    from stochastic_warfare.simulation.scenario import parse_campaign_scenario_config
    from stochastic_warfare.space.catalog import SpaceCatalog

    bad_side_cfg = _minimal_config()
    bad_side_cfg["sides"][0]["side"] = "allies"
    bad_side_cfg["sides"][1]["side"] = "axis"
    bad_side_cfg["space_config"] = {
        "enable_space": True,
        "constellation_ids": [blue_imint["constellation_id"]],
    }
    parsed_bad = parse_campaign_scenario_config(bad_side_cfg)
    assert parsed_bad.space_config is not None
    with pytest.raises(ValueError, match="belongs to side 'blue'"):
        SpaceCatalog.load(Path("data")).resolve(
            parsed_bad.space_config,
            scenario_sides={"allies", "axis"},
        )


async def test_editor_era_commanders_and_initial_plus_arriving_schools_provenance(client):
    # Fetch era-specific WW2 commander catalog and school catalog, as the editor does.
    cmd_resp = await client.get("/api/meta/commanders", params={"era": "ww2"})
    assert cmd_resp.status_code == 200
    ww2_ids = {c["profile_id"] for c in cmd_resp.json()}
    assert "aggressive_patton" in ww2_ids
    assert "operational_zhukov" in ww2_ids

    cfg = {
        "name": "Phase 136 WW2 Editor Provenance",
        "date": "1944-07-01",
        "era": "ww2",
        "duration_hours": 4.0,
        "tick_duration_seconds": 60.0,
        "terrain": {"width_m": 5000, "height_m": 5000, "cell_size_m": 100},
        "sides": [
            {
                "side": "blue",
                "commander_profile": "aggressive_patton",
                "units": [{"unit_type": "sherman_m4a3", "count": 1}],
            },
            {
                "side": "red",
                "commander_profile": "operational_zhukov",
                "units": [{"unit_type": "panther", "count": 1}],
            },
        ],
        "reinforcements": [
            {
                "side": "blue",
                "arrival_time_s": 60.0,
                "position": [1000.0, 2500.0],
                "units": [{"unit_type": "sherman_m4a3", "count": 1}],
            },
        ],
        "school_config": {
            "unit_assignments": {
                "blue_sherman_m4a3_0000": "maneuverist",
                "red_panther_0000": "attrition",
                "reinforce_blue_0000_sherman_m4a3_0000": "maneuverist",
            },
        },
        "escalation_config": {
            "hysteresis_factor": 0.65,
            "cooldown_s": 1800.0,
        },
        "dew_config": {
            "cooldown_multiplier": 2.0,
            "min_transmittance": 0.05,
        },
    }
    validation = await client.post("/api/scenarios/validate", json={"config": cfg})
    assert validation.status_code == 200
    assert validation.json() == {"valid": True, "errors": []}

    run_resp = await client.post("/api/runs/from-config", json={"config": cfg, "seed": 136, "max_ticks": 5})
    assert run_resp.status_code == 202, run_resp.text
    payload = await _wait_for_terminal_run(client, run_resp.json()["run_id"])
    assert payload["status"] == "completed", payload

    provenance = payload["result"]["provenance"]
    initial = {a["unit_id"]: (a["commander_profile_id"], a["doctrine_school_id"]) for a in provenance["initial_unit_assignments"]}
    arriving = {a["unit_id"]: (a["commander_profile_id"], a["doctrine_school_id"]) for a in provenance["arriving_unit_assignments"]}
    assert initial == {
        "blue_sherman_m4a3_0000": ("aggressive_patton", "maneuverist"),
        "red_panther_0000": ("operational_zhukov", "attrition"),
    }
    assert arriving == {
        "reinforce_blue_0000_sherman_m4a3_0000": ("aggressive_patton", "maneuverist"),
    }

    # Negative control: WW2-only commander fails under modern era.
    modern_bad = {**cfg, "era": "modern"}
    bad_run = await client.post("/api/runs/from-config", json={"config": modern_bad, "seed": 136, "max_ticks": 1})
    assert bad_run.status_code == 422

    # Negative control: retired Phase 137 dead DEW field fails validate & submission.
    dead_dew = {**cfg, "dew_config": {"dew_fire_probability": 0.8}}
    dead_val = await client.post("/api/scenarios/validate", json={"config": dead_dew})
    assert dead_val.json()["valid"] is False
    dead_run = await client.post("/api/runs/from-config", json={"config": dead_dew, "seed": 136, "max_ticks": 1})
    assert dead_run.status_code == 422
