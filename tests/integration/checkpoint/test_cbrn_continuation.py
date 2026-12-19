"""Phase 124 / REM-037 v119 TYPED_ATOMIC checkpoint continuation and tamper proofs."""

from __future__ import annotations

from functools import lru_cache
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.context_checkpoint import (
    CheckpointOwnerDisposition,
    _TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES,
    _checkpoint_owner_disposition,
)
from stochastic_warfare.simulation.engine import (
    RuntimeExecutionMode,
    _CHECKPOINT_VERSION,
)
from stochastic_warfare.simulation.recorder import SimulationRecorder
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
_HASHSEED_MARKER = "PHASE124_HASHSEED_RESULT="


def _cbrn_continuation_raw(
    *,
    enable_cbrn: bool = True,
    era: str = "modern",
) -> dict[str, Any]:
    base = yaml.safe_load(
        (DATA_DIR / "scenarios/test_scenario/scenario.yaml").read_text(encoding="utf-8"),
    )
    if era == "ww1":
        return {
            "name": "Phase 124 WW1 Checkpoint Control",
            "date": "1915-04-22T17:00:00Z",
            "duration_hours": 1.0,
            "era": "ww1",
            "tick_duration_seconds": 10.0,
            "terrain": {
                "width_m": 10000.0,
                "height_m": 10000.0,
                "cell_size_m": 100.0,
                "base_elevation_m": 100.0,
                "terrain_type": "flat_desert",
            },
            "sides": [
                {
                    "side": "blue",
                    "units": [
                        {
                            "unit_type": "british_infantry_platoon",
                            "count": 1,
                            "position": [5000.0, 5000.0],
                        },
                    ],
                },
                {
                    "side": "red",
                    "units": [
                        {
                            "unit_type": "fk96_battery",
                            "count": 1,
                            "position": [5000.0, 2000.0],
                        },
                    ],
                },
            ],
            "calibration_overrides": {
                "roe_level": "WEAPONS_HOLD",
                "defensive_sides": ["blue", "red"],
            },
            "cbrn_config": {
                "enable_cbrn": enable_cbrn,
                "auto_mopp_response": False,
                "delivery_assets": [
                    {
                        "asset_id": "ww1_chlorine_bty",
                        "owner_side": "red",
                        "owner_unit_id": "red_fk96_battery_0000",
                        "source_equipment_index": 0,
                        "weapon_id": "77mm_fk96",
                        "delivery_method": "artillery",
                        "payload_kind": "chemical_biological_radiological",
                        "allowed_agent_ids": ["chlorine"],
                        "rounds_available": 4,
                        "reload_time_s": 0.0,
                    },
                ],
                "scheduled_actions": [
                    {
                        "action_type": "agent_release",
                        "action_id": "ww1_gas_1",
                        "asset_id": "ww1_chlorine_bty",
                        "agent_id": "chlorine",
                        "target_position": [5000.0, 5000.0],
                        "time_s": 10.0,
                        "quantity_kg": 150.0,
                        "rounds_required": 2,
                        "authorization": {
                            "authorized": True,
                            "level": "theater_command",
                            "authority_id": "red_corps_cmd",
                            "order_reference": "WW1-GAS-1",
                        },
                    },
                ],
            },
        }

    return {
        "name": "Phase 124 CBRN Checkpoint Continuation",
        "date": base["date"],
        "duration_hours": 1.0,
        "era": "modern",
        "tick_duration_seconds": 10.0,
        "terrain": {
            "width_m": 10000.0,
            "height_m": 10000.0,
            "cell_size_m": 100.0,
            "base_elevation_m": 100.0,
            "terrain_type": "flat_desert",
        },
        "sides": [
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_rifle_squad",
                        "count": 1,
                        "position": [5000.0, 5000.0],
                    },
                    {
                        "unit_type": "us_rifle_squad",
                        "count": 1,
                        "position": [5000.0, 5150.0],
                    },
                    {
                        "unit_type": "m1a2",
                        "count": 1,
                        "position": [5000.0, 7200.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "m109a6",
                        "count": 2,
                        "position": [5000.0, 1000.0],
                    },
                ],
            },
        ],
        "calibration_overrides": {
            "roe_level": "WEAPONS_HOLD",
            "defensive_sides": ["blue", "red"],
        },
        "cbrn_config": {
            "enable_cbrn": enable_cbrn,
            "auto_mopp_response": True,
            "default_mopp_level": 0,
            "delivery_assets": [
                {
                    "asset_id": "c1",
                    "owner_side": "red",
                    "owner_unit_id": "red_m109a6_0000",
                    "source_equipment_index": 0,
                    "weapon_id": "m284_155mm",
                    "delivery_method": "artillery",
                    "delivery_profile_id": "artillery_chemical_shell",
                    "payload_kind": "chemical_biological_radiological",
                    "allowed_agent_ids": ["sarin"],
                    "rounds_available": 6,
                    "reload_time_s": 0.0,
                },
                {
                    "asset_id": "c2",
                    "owner_side": "red",
                    "owner_unit_id": "red_m109a6_0001",
                    "source_equipment_index": 0,
                    "weapon_id": "m284_155mm",
                    "delivery_method": "artillery",
                    "delivery_profile_id": "artillery_chemical_shell",
                    "payload_kind": "chemical_biological_radiological",
                    "allowed_agent_ids": ["mustard"],
                    "rounds_available": 1,
                    "reload_time_s": 0.0,
                },
                {
                    "asset_id": "n1",
                    "owner_side": "red",
                    "owner_unit_id": "red_m109a6_0000",
                    "source_equipment_index": 0,
                    "weapon_id": "m284_155mm",
                    "delivery_method": "artillery",
                    "payload_kind": "nuclear",
                    "nuclear_weapon_id": "tactical_10kt",
                    "rounds_available": 1,
                    "reload_time_s": 0.0,
                },
            ],
            "scheduled_actions": [
                {
                    "action_type": "agent_release",
                    "action_id": "a1_sarin",
                    "asset_id": "c1",
                    "agent_id": "sarin",
                    "target_position": [5000.0, 5000.0],
                    "time_s": 10.0,
                    "quantity_kg": 10.0,
                    "rounds_required": 3,
                    "authorization": {
                        "authorized": True,
                        "level": "theater_command",
                        "authority_id": "red_theater_cmd",
                        "order_reference": "CP-A1",
                    },
                },
                {
                    "action_type": "agent_release",
                    "action_id": "a2_mustard_ok",
                    "asset_id": "c2",
                    "agent_id": "mustard",
                    "target_position": [5000.0, 5150.0],
                    "time_s": 20.0,
                    "quantity_kg": 3.0,
                    "rounds_required": 1,
                    "authorization": {
                        "authorized": True,
                        "level": "theater_command",
                        "authority_id": "red_theater_cmd",
                        "order_reference": "CP-A2",
                    },
                },
                {
                    "action_type": "agent_release",
                    "action_id": "a3_mustard_empty",
                    "asset_id": "c2",
                    "agent_id": "mustard",
                    "target_position": [5000.0, 5150.0],
                    "time_s": 20.0,
                    "quantity_kg": 3.0,
                    "rounds_required": 1,
                    "authorization": {
                        "authorized": True,
                        "level": "theater_command",
                        "authority_id": "red_theater_cmd",
                        "order_reference": "CP-A3",
                    },
                },
                {
                    "action_type": "nuclear_detonation",
                    "action_id": "a4_nuke",
                    "asset_id": "n1",
                    "nuclear_weapon_id": "tactical_10kt",
                    "target_position": [5000.0, 5000.0],
                    "time_s": 30.0,
                    "yield_kt": 10.0,
                    "airburst": False,
                    "rounds_required": 1,
                    "authorization": {
                        "authorized": True,
                        "level": "national_command_authority",
                        "authority_id": "red_nca",
                        "order_reference": "CP-A4",
                    },
                },
            ],
        },
    }


def _make_started_recorder(ctx: Any) -> SimulationRecorder:
    recorder = SimulationRecorder(ctx.event_bus)
    recorder.start()
    return recorder


@lru_cache(maxsize=8)
def _prepared_scenario(enable_cbrn: bool, era: str) -> Any:
    config = CampaignScenarioConfig.model_validate(
        _cbrn_continuation_raw(enable_cbrn=enable_cbrn, era=era),
    )
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id="cp"),),
    )


def _build_session(
    *,
    seed: int = 42,
    enable_cbrn: bool = True,
    era: str = "modern",
    max_ticks: int = 8,
) -> RuntimeSession:
    prepared = _prepared_scenario(enable_cbrn, era)
    return prepared.build(
        "cp",
        seed=seed,
        max_ticks=max_ticks,
        campaign_config=CampaignConfig(enable_strategic_movement=False),
        recorder_factory=_make_started_recorder,
        execution_mode=RuntimeExecutionMode.STRICT,
    )


def test_cbrn_checkpoint_version_is_v119_and_owner_is_typed_atomic() -> None:
    assert _CHECKPOINT_VERSION == 120
    assert "cbrn_engine" in _TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES
    assert (
        _checkpoint_owner_disposition("cbrn_engine")
        is CheckpointOwnerDisposition.TYPED_ATOMIC
    )


def test_fresh_and_inplace_byte_checkpoint_continuation_across_schedule_phases() -> None:
    control = _build_session(seed=42)
    checkpoints: dict[int, bytes] = {0: control.engine.checkpoint()}

    for tick in range(1, 6):
        control.step()
        checkpoints[tick] = control.engine.checkpoint()

    # Verify all 4 scheduled actions reached expected terminal dispositions
    cbrn_ctrl = control.context.cbrn_engine
    assert cbrn_ctrl is not None
    assert cbrn_ctrl.scheduled_action_record("a1_sarin")["disposition"] == "executed"
    assert cbrn_ctrl.scheduled_action_record("a2_mustard_ok")["disposition"] == "executed"
    assert cbrn_ctrl.scheduled_action_record("a3_mustard_empty")["disposition"] == "failed"
    assert cbrn_ctrl.scheduled_action_record("a3_mustard_empty")["failure_reason"] == "insufficient_delivery_inventory"
    assert cbrn_ctrl.scheduled_action_record("a4_nuke")["disposition"] == "executed"
    assert cbrn_ctrl._nuclear is not None
    assert cbrn_ctrl._nuclear._detonation_count == 1

    final_bytes = checkpoints[5]
    final_events = copy.deepcopy(control.recorder.events)
    final_cbrn_rng = copy.deepcopy(
        control.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state,
    )
    assert len([e for e in final_events if e.event_type == "CBRNActionExecutedEvent"]) == 3
    assert len([e for e in final_events if e.event_type == "CBRNActionFailedEvent"]) == 1

    # Fresh session continuations from ticks 0, 1, 2, 3, 4
    gz_pos = Position(5000.0, 5000.0, 0.0)
    control_final_elev = float(control.context.heightmap.elevation_at(gz_pos))
    assert control_final_elev < 100.0  # Crater formed at ground zero
    for resume_tick in (0, 1, 2, 3, 4):
        fresh = _build_session(seed=999_124 + resume_tick)
        fresh.engine.restore(checkpoints[resume_tick])
        assert fresh.engine.checkpoint() == checkpoints[resume_tick]
        if resume_tick >= 3:
            assert float(fresh.context.heightmap.elevation_at(gz_pos)) == control_final_elev
        for _ in range(5 - resume_tick):
            fresh.step()
        assert fresh.engine.checkpoint() == final_bytes
        assert float(fresh.context.heightmap.elevation_at(gz_pos)) == control_final_elev
        assert fresh.recorder.events == final_events
        assert (
            fresh.context.rng_manager.get_stream(ModuleId.CBRN).bit_generator.state
            == final_cbrn_rng
        )
        # Verify tuple preservation on restored EMPEvent & CBRNActionExecutedEvent
        for ev in fresh.recorder.events:
            if ev.event_type in {"EMPEvent", "CBRNActionExecutedEvent"}:
                assert isinstance(ev.data["affected_unit_ids"], tuple)

    # In-place restore on a heavily mutated session (stepped past nuclear detonation -> rewound to tick 1)
    inplace = _build_session(seed=777_124)
    for _ in range(4):
        inplace.step()
    assert inplace.context.cbrn_engine._nuclear._detonation_count == 1
    assert float(inplace.context.heightmap.elevation_at(gz_pos)) == control_final_elev
    inplace.engine.restore(checkpoints[1])
    assert inplace.engine.checkpoint() == checkpoints[1]
    assert float(inplace.context.heightmap.elevation_at(gz_pos)) == 100.0  # Crater rolled back
    assert inplace.context.cbrn_engine._nuclear._detonation_count == 0
    assert inplace.context.cbrn_engine.scheduled_action_record("a4_nuke")["disposition"] == "pending"
    for _ in range(4):
        inplace.step()
    assert inplace.engine.checkpoint() == final_bytes
    assert float(inplace.context.heightmap.elevation_at(gz_pos)) == control_final_elev
    assert inplace.recorder.events == final_events


@pytest.mark.parametrize(
    ("source_tick", "tamper_kind", "expected_match"),
    [
        (1, "schema_mismatch", "Unsupported CBRN checkpoint schema"),
        (1, "extra_key", "invalid key topology"),
        (1, "fingerprint_drift", "configuration_fingerprint disagrees"),
        (1, "config_drift", "config disagrees"),
        (1, "unknown_mopp_unit", "unknown unit"),
        (1, "invalid_mopp_level", "mopp_levels"),
        (1, "asset_topology_drift", "delivery_assets topology"),
        (1, "asset_owner_drift", "owner/weapon binding drifted"),
        (1, "inventory_conservation", "inventory conservation mismatch"),
        (1, "past_due_pending", "Past-due CBRN action"),
        (0, "tick0_executed", "cannot be executed at tick 0"),
        (1, "future_execution_time", "executed in the future"),
        (1, "invalid_disposition", "invalid disposition"),
        (2, "invalid_failure_reason", "invalid failure_reason"),
        (1, "invalid_receipt", "receipt mismatch"),
        (1, "unregistered_puff_agent", "unregistered agent"),
        (1, "negative_contamination", "contains invalid values"),
        (1, "wrong_grid_shape", "grid_shape disagrees"),
        (1, "assessed_exceeds_dosage", "assessed_dosage exceeds cumulative dosage"),
        (3, "detonation_count_underflow", "nuclear.detonation_count"),
        (3, "invalid_crater_elevation", "after_elev cannot exceed before_elev"),
        (1, "missing_cbrn_on_enabled", "missing=\\['cbrn_engine'\\]"),
    ],
)
def test_tampered_cbrn_checkpoints_rejected_atomically_with_zero_mutation_and_valid_retry(
    source_tick: int,
    tamper_kind: str,
    expected_match: str,
) -> None:
    source = _build_session(seed=42)
    for _ in range(source_tick):
        source.step()
    valid_bytes = source.engine.checkpoint()
    tampered = copy.deepcopy(source.engine.get_state())
    cbrn_state = tampered["context"]["cbrn_engine"]

    if tamper_kind == "schema_mismatch":
        cbrn_state["checkpoint_schema"] = "cbrn_atomic_v999"
    elif tamper_kind == "extra_key":
        cbrn_state["rogue_field"] = 1
    elif tamper_kind == "fingerprint_drift":
        cbrn_state["configuration_fingerprint"] = "0" * 64
    elif tamper_kind == "config_drift":
        cbrn_state["config"]["auto_mopp_response"] = False
    elif tamper_kind == "unknown_mopp_unit":
        cbrn_state["mopp_levels"]["ghost_unit_9999"] = 4
    elif tamper_kind == "invalid_mopp_level":
        blue_uid = source.context.units_by_side["blue"][0].entity_id
        cbrn_state["mopp_levels"][blue_uid] = 5
    elif tamper_kind == "asset_topology_drift":
        cbrn_state["delivery_assets"].pop("c1")
    elif tamper_kind == "asset_owner_drift":
        cbrn_state["delivery_assets"]["c1"]["owner_unit_id"] = "red_m109a6_9999"
    elif tamper_kind == "inventory_conservation":
        cbrn_state["delivery_assets"]["c1"]["rounds_remaining"] = 6
    elif tamper_kind == "past_due_pending":
        rec = cbrn_state["scheduled_actions"][0]
        rec["disposition"] = "pending"
        rec["executed_time_s"] = None
        rec["rounds_expended"] = 0
        rec["failure_reason"] = None
        rec["effect_receipt"] = None
        cbrn_state["delivery_assets"]["c1"]["rounds_remaining"] = 6
    elif tamper_kind == "tick0_executed":
        rec = cbrn_state["scheduled_actions"][0]
        rec["disposition"] = "executed"
        rec["executed_time_s"] = 10.0
        rec["rounds_expended"] = 3
        rec["effect_receipt"] = {"agent_id": "sarin", "puff_id": "puff_0"}
        cbrn_state["delivery_assets"]["c1"]["rounds_remaining"] = 3
    elif tamper_kind == "future_execution_time":
        cbrn_state["scheduled_actions"][0]["executed_time_s"] = 999.0
    elif tamper_kind == "invalid_disposition":
        cbrn_state["scheduled_actions"][0]["disposition"] = "bogus"
    elif tamper_kind == "invalid_failure_reason":
        cbrn_state["scheduled_actions"][2]["failure_reason"] = "made_up_reason"
    elif tamper_kind == "invalid_receipt":
        cbrn_state["scheduled_actions"][0]["effect_receipt"]["agent_id"] = "vx"
    elif tamper_kind == "unregistered_puff_agent":
        cbrn_state["dispersal"]["puffs"][0]["agent_id"] = "unregistered_agent"
    elif tamper_kind == "negative_contamination":
        cbrn_state["contamination"]["airborne"]["sarin"][0][0] = -1.0
    elif tamper_kind == "wrong_grid_shape":
        cbrn_state["contamination"]["grid_shape"] = [2, 2]
    elif tamper_kind == "assessed_exceeds_dosage":
        blue_uid = next(iter(cbrn_state["casualty"]["dosages"]))
        cbrn_state["casualty"]["dosages"][blue_uid]["assessed_dosages"]["sarin"] = 1.0e9
    elif tamper_kind == "detonation_count_underflow":
        cbrn_state["nuclear"]["detonation_count"] = 0
    elif tamper_kind == "invalid_crater_elevation":
        cbrn_state["nuclear"]["crater_records"][0]["heightmap_cells"][0][3] = 999.0
    elif tamper_kind == "missing_cbrn_on_enabled":
        del tampered["context"]["cbrn_engine"]
    else:
        raise AssertionError(f"Unhandled tamper_kind {tamper_kind!r}")

    fresh_target = _build_session(seed=111)
    mutated_target = _build_session(seed=222)
    mutated_target.step()
    mutated_target.step()

    for target in (fresh_target, mutated_target):
        before_bytes = target.engine.checkpoint()
        before_events = copy.deepcopy(target.recorder.events)
        with pytest.raises(ValueError, match=expected_match):
            target.engine.set_state(copy.deepcopy(tampered))
        assert target.engine.checkpoint() == before_bytes
        assert target.recorder.events == before_events
        # Valid retry succeeds cleanly after failed atomic restore
        target.engine.restore(valid_bytes)
        assert target.engine.checkpoint() == valid_bytes


def test_disabled_runtime_rejects_extra_cbrn_state_and_ww1_rejects_nuclear_state() -> None:
    enabled = _build_session(seed=42, enable_cbrn=True)
    enabled.step()
    enabled_cbrn = copy.deepcopy(enabled.engine.get_state()["context"]["cbrn_engine"])

    disabled = _build_session(seed=42, enable_cbrn=False)
    disabled.step()
    before_disabled = disabled.engine.checkpoint()
    tampered_disabled = copy.deepcopy(disabled.engine.get_state())
    tampered_disabled["context"]["cbrn_engine"] = enabled_cbrn
    with pytest.raises(ValueError, match="extra=\\['cbrn_engine'\\]"):
        disabled.engine.set_state(tampered_disabled)
    assert disabled.engine.checkpoint() == before_disabled

    ww1 = _build_session(seed=42, enable_cbrn=True, era="ww1")
    ww1.step()
    before_ww1 = ww1.engine.checkpoint()
    tampered_ww1 = copy.deepcopy(ww1.engine.get_state())
    tampered_ww1["context"]["cbrn_engine"]["nuclear"] = {
        "detonation_count": 0,
        "config": {},
    }
    with pytest.raises(ValueError, match="without NuclearEffectsEngine"):
        ww1.engine.set_state(tampered_ww1)
    assert ww1.engine.checkpoint() == before_ww1


def _hashseed_probe_result() -> dict[str, str]:
    sess = _build_session(seed=42)
    for _ in range(4):
        sess.step()
    cp = json.loads(sess.engine.checkpoint().decode("utf-8"))
    payload = {
        "cbrn_engine": cp["context"]["cbrn_engine"],
        "cbrn_rng": cp["context"]["rng"]["streams"]["cbrn"],
        "event_types": [
            (ev.tick, ev.event_type, ev.source) for ev in sess.recorder.events
        ],
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return {"phase124_sha256": hashlib.sha256(encoded).hexdigest()}


def test_cbrn_output_is_independent_of_python_hash_seed() -> None:
    results: list[dict[str, str]] = []
    for hash_seed in ("1", "987654"):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = hash_seed
        env["PHASE124_HASHSEED_PROBE"] = "1"
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve())],
            cwd=ROOT,
            env=env,
            capture_output=True,
            check=True,
            text=True,
        )
        result_line = next(
            line
            for line in completed.stdout.splitlines()
            if line.startswith(_HASHSEED_MARKER)
        )
        results.append(json.loads(result_line.removeprefix(_HASHSEED_MARKER)))
    assert results[1] == results[0]


if __name__ == "__main__" and os.environ.get("PHASE124_HASHSEED_PROBE") == "1":
    print(_HASHSEED_MARKER + json.dumps(_hashseed_probe_result(), sort_keys=True))
