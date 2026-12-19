"""v119 TYPED_ATOMIC checkpoint continuation, tamper/split-brain, and aggregation tests for Phase 119 / REM-032."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.combat.concealment import ConcealmentState
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.aggregation_state import unsupported_aggregation_owner_names
from stochastic_warfare.simulation.context_checkpoint import (
    CheckpointOwnerDisposition,
    _checkpoint_owner_disposition,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.runtime import RuntimeSession
from tests.integration.unconventional.test_guerrilla_concealment_lifecycle import (
    _advance_until_concealed,
    _build_session,
    _guerrilla_unit,
    _make_coin_config,
)

ROOT = Path(__file__).resolve().parents[3]


def _make_branch_session(branch: str, *, seed: int = 42) -> RuntimeSession:
    if branch == "re_emerge":
        cfg = _make_coin_config(
            concealment_enabled=True,
            guerrilla_pos=(5_000.0, 5_000.0),
            blue_pos=(5_000.0, 4_900.0),
            blue_squad_count=1,
            min_concealment_duration_s=20.0,
            max_concealment_duration_s=20.0,
            re_emergence_safe_enemy_distance_m=10_000.0,
            dispersal_casualty_threshold=0.90,
            screening_base_hazard_per_hour=0.0,
            enable_fow=True,
        )
    elif branch == "discover":
        cfg = _make_coin_config(
            concealment_enabled=True,
            guerrilla_pos=(5_000.0, 5_000.0),
            blue_pos=(5_000.0, 4_900.0),
            blue_squad_count=1,
            min_concealment_duration_s=3600.0,
            max_concealment_duration_s=3600.0,
            screening_radius_m=500.0,
            screening_base_hazard_per_hour=300.0,
            dispersal_casualty_threshold=0.90,
            city_disposition="FRIENDLY",
            enable_fow=True,
        )
    elif branch == "disperse":
        cfg = _make_coin_config(
            concealment_enabled=True,
            guerrilla_pos=(5_000.0, 5_000.0),
            blue_pos=(5_000.0, 4_900.0),
            blue_squad_count=4,
            disengage_threshold=0.05,
            dispersal_casualty_threshold=0.50,
            min_concealment_duration_s=15.0,
            max_concealment_duration_s=15.0,
            screening_base_hazard_per_hour=0.0,
            enable_fow=True,
        )
    else:
        raise AssertionError(f"Unknown branch: {branch}")
    return _build_session(cfg, seed=seed, max_ticks=80)


def test_checkpoint_version_and_typed_atomic_dispositions() -> None:
    assert _CHECKPOINT_VERSION == 120
    assert (
        _checkpoint_owner_disposition("unconventional_engine")
        is CheckpointOwnerDisposition.TYPED_ATOMIC
    )
    assert (
        _checkpoint_owner_disposition("population_manager")
        is CheckpointOwnerDisposition.TYPED_ATOMIC
    )


@pytest.mark.parametrize(
    ("branch", "expected_final_state"),
    [
        ("re_emerge", ConcealmentState.RE_EMERGED),
        ("discover", ConcealmentState.DISCOVERED),
        ("disperse", ConcealmentState.DISPERSED),
    ],
)
def test_v119_fresh_and_inplace_continuation_across_concealment_branches(
    branch: str,
    expected_final_state: ConcealmentState,
) -> None:
    control = _make_branch_session(branch, seed=42)
    guerrilla = _guerrilla_unit(control)
    _advance_until_concealed(control)
    # Advance one tick so non-battle FOW purge has run and we checkpoint mid-concealment
    control.step()
    assert control.context.unconventional_engine.is_unit_concealed(guerrilla.entity_id)

    checkpoint_at_t = control.engine.checkpoint()
    parsed = json.loads(checkpoint_at_t.decode("utf-8"))
    assert parsed["checkpoint_version"] == 120
    assert parsed["context"]["unconventional_engine"]["schema_version"] == 1
    assert parsed["context"]["unconventional_engine"]["concealment"]["enabled"] is True
    assert "population_manager" in parsed["context"]

    # Continue uninterrupted control through target terminal transition
    continuation_ticks = 25 if branch == "discover" else 12
    for _ in range(continuation_ticks):
        control.step()
    assert (
        control.context.unconventional_engine.unit_concealment_state(guerrilla.entity_id)
        is expected_final_state
    )
    uninterrupted_final = control.engine.checkpoint()

    # 1. In-place restore and continuation
    control.engine.restore(checkpoint_at_t)
    assert control.engine.checkpoint() == checkpoint_at_t
    for _ in range(continuation_ticks):
        control.step()
    assert control.engine.checkpoint() == uninterrupted_final

    # 2. Fresh-session restore and continuation
    fresh = _make_branch_session(branch, seed=42)
    fresh.engine.restore(checkpoint_at_t)
    assert fresh.engine.checkpoint() == checkpoint_at_t
    for _ in range(continuation_ticks):
        fresh.step()
    assert fresh.engine.checkpoint() == uninterrupted_final


def test_cross_process_pythonhashseed_checkpoint_byte_invariance() -> None:
    script = (
        "import hashlib\n"
        "from tests.integration.checkpoint.test_concealment_continuation import _make_branch_session\n"
        "from tests.integration.unconventional.test_guerrilla_concealment_lifecycle import _advance_until_concealed\n"
        "sess = _make_branch_session('re_emerge', seed=42)\n"
        "_advance_until_concealed(sess)\n"
        "for _ in range(6):\n"
        "    sess.step()\n"
        "raw = sess.engine.checkpoint()\n"
        "print(len(raw), hashlib.sha256(raw).hexdigest())\n"
    )
    outputs: list[str] = []
    for hash_seed in ("1", "999"):
        env = {**os.environ, "PYTHONHASHSEED": hash_seed}
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(proc.stdout.strip())
    assert outputs[0] == outputs[1], f"PYTHONHASHSEED divergence: {outputs}"


def _mutate_concealment_payload(base_state: dict[str, Any], case_name: str) -> dict[str, Any]:
    tampered = copy.deepcopy(base_state)
    ctx_state = tampered["context"]
    uw = ctx_state["unconventional_engine"]
    conceal = uw["concealment"]
    records = conceal["records"]
    unit_id = next(iter(sorted(records)))
    rec = records[unit_id]

    if case_name == "missing_unconventional_key":
        del ctx_state["unconventional_engine"]
    elif case_name == "missing_population_key":
        del ctx_state["population_manager"]
    elif case_name == "wrong_schema_version":
        uw["schema_version"] = 99
    elif case_name == "enabled_mismatch":
        conceal["enabled"] = False
    elif case_name == "config_fingerprint_mismatch":
        conceal["config_fingerprint"] = "0" * 64
    elif case_name == "unknown_unit_id":
        ghost = copy.deepcopy(rec)
        ghost["unit_id"] = "red_ghost_999"
        records["red_ghost_999"] = ghost
    elif case_name == "wrong_unit_side":
        rec["side"] = "blue"
    elif case_name == "split_brain_concealed_unit_routing_status":
        for u_dict in ctx_state["units_by_side"]["red"]:
            if u_dict["entity_id"] == unit_id:
                u_dict["status"] = int(UnitStatus.ROUTING)
    elif case_name == "split_brain_concealed_unit_destroyed_status":
        for u_dict in ctx_state["units_by_side"]["red"]:
            if u_dict["entity_id"] == unit_id:
                u_dict["status"] = int(UnitStatus.DESTROYED)
    elif case_name == "split_brain_concealed_morale_routed":
        # MoraleRuntime claims ROUTED while concealment says CONCEALED!
        ctx_state["morale_runtime"]["active_records"][unit_id]["current_state"] = int(MoraleState.ROUTED)
        for u_dict in ctx_state["units_by_side"]["red"]:
            if u_dict["entity_id"] == unit_id:
                u_dict["status"] = int(UnitStatus.ROUTING)
    elif case_name == "concealed_below_density_threshold":
        rec["blend_population_density_per_km2"] = 100.0
    elif case_name == "concealed_blend_position_out_of_bounds":
        rec["blend_position"] = [-500.0, 5000.0, 0.0]
    elif case_name == "concealed_blend_position_unpopulated_cell":
        rec["blend_position"] = [12_000.0, 12_000.0, 0.0]
    elif case_name == "concealed_region_id_mismatch":
        rec["blend_region_id"] = "fabricated_city"
    elif case_name == "chronology_future_transition_time":
        rec["last_transition_time_s"] = 999_999.0
    elif case_name == "chronology_out_of_bounds_duration":
        rec["re_emerge_due_time_s"] = rec["entered_time_s"] + 999_999.0
    elif case_name == "concealed_zero_cycles":
        rec["concealment_cycles"] = 0
    elif case_name == "population_raster_tamper":
        ctx_state["population_manager"]["density"][0][0] = 5000.0
    elif case_name == "population_region_boundary_tamper":
        ctx_state["population_manager"]["regions"][0]["boundary"][0][0] += 50.0
    elif case_name == "legacy_unconventional_payload_rejected":
        ctx_state["unconventional_engine"] = {"next_id": 0, "ieds": {}}
    elif case_name == "split_brain_dispersed_incapacitated_while_active":
        # DISPERSED with last_cause='unit_incapacitated' while live_unit.status == ACTIVE
        rec["state"] = "dispersed"
        rec["entered_time_s"] = None
        rec["re_emerge_due_time_s"] = None
        rec["last_cause"] = "unit_incapacitated"
        rec["blend_cooldown_until_s"] = rec["last_transition_time_s"]
    elif case_name == "split_brain_dispersed_catastrophic_while_destroyed":
        # DISPERSED with last_cause='catastrophic_dispersal' while live_unit.status == DESTROYED
        rec["state"] = "dispersed"
        rec["entered_time_s"] = None
        rec["re_emerge_due_time_s"] = None
        rec["last_cause"] = "catastrophic_dispersal"
        rec["blend_cooldown_until_s"] = rec["last_transition_time_s"]
        for u_dict in ctx_state["units_by_side"]["red"]:
            if u_dict["entity_id"] == unit_id:
                u_dict["status"] = int(UnitStatus.DESTROYED)
    elif case_name == "chronology_entered_before_last_transition":
        rec["entered_time_s"] = max(0.0, rec["last_transition_time_s"] - 1.0)
        if rec["last_transition_time_s"] == 0.0:
            rec["last_transition_time_s"] = 1.0
    elif case_name == "chronology_concealed_cooldown_disagrees_with_re_emerge":
        rec["blend_cooldown_until_s"] = rec["re_emerge_due_time_s"] + 10.0
    elif case_name == "split_brain_concealed_position_disagrees_with_live_unit":
        # Shift blend_position slightly inside same populated zone while live unit stays at (5000, 5000)
        rec["blend_position"] = [
            rec["blend_position"][0] + 50.0,
            rec["blend_position"][1],
            rec["blend_position"][2],
        ]
    elif case_name == "non_guerrilla_unit_concealment_record":
        blue_unit = ctx_state["units_by_side"]["blue"][0]
        blue_id = blue_unit["entity_id"]
        blue_pos = blue_unit["position"]
        forged = copy.deepcopy(rec)
        forged["unit_id"] = blue_id
        forged["side"] = "blue"
        forged["blend_position"] = [float(blue_pos[0]), float(blue_pos[1]), float(blue_pos[2])]
        records[blue_id] = forged
    else:
        raise AssertionError(f"Unknown tamper case: {case_name}")
    return tampered


@pytest.mark.parametrize(
    "case_name",
    [
        "missing_unconventional_key",
        "missing_population_key",
        "wrong_schema_version",
        "enabled_mismatch",
        "config_fingerprint_mismatch",
        "unknown_unit_id",
        "wrong_unit_side",
        "split_brain_concealed_unit_routing_status",
        "split_brain_concealed_unit_destroyed_status",
        "split_brain_concealed_morale_routed",
        "concealed_below_density_threshold",
        "concealed_blend_position_out_of_bounds",
        "concealed_blend_position_unpopulated_cell",
        "concealed_region_id_mismatch",
        "chronology_future_transition_time",
        "chronology_out_of_bounds_duration",
        "concealed_zero_cycles",
        "population_raster_tamper",
        "population_region_boundary_tamper",
        "legacy_unconventional_payload_rejected",
        "split_brain_dispersed_incapacitated_while_active",
        "split_brain_dispersed_catastrophic_while_destroyed",
        "chronology_entered_before_last_transition",
        "chronology_concealed_cooldown_disagrees_with_re_emerge",
        "split_brain_concealed_position_disagrees_with_live_unit",
        "non_guerrilla_unit_concealment_record",
    ],
)
def test_v119_concealment_tamper_and_split_brain_fail_closed_atomically(case_name: str) -> None:
    session = _make_branch_session("re_emerge", seed=42)
    _advance_until_concealed(session)
    session.step()

    valid_bytes = session.engine.checkpoint()
    valid_state = json.loads(valid_bytes.decode("utf-8"))

    # Advance 2 more ticks so live state differs from valid_bytes
    session.step()
    session.step()
    live_before = session.engine.checkpoint()
    assert live_before != valid_bytes

    tampered_state = _mutate_concealment_payload(valid_state, case_name)
    tampered_bytes = json.dumps(tampered_state, sort_keys=True).encode("utf-8")

    with pytest.raises(ValueError):
        session.engine.restore(tampered_bytes)

    # Atomic rollback invariant: live runtime bytes are 100% untouched!
    assert session.engine.checkpoint() == live_before


def test_aggregation_fails_closed_when_concealment_enabled_and_allows_when_disabled() -> None:
    enabled_sess = _make_branch_session("re_emerge", seed=42)
    enabled_unsupported = unsupported_aggregation_owner_names(enabled_sess.context)
    assert "unconventional_engine" in enabled_unsupported
    assert "population_manager" not in enabled_unsupported

    disabled_sess = _build_session(
        _make_coin_config(concealment_enabled=False, with_population=True),
        seed=42,
    )
    disabled_unsupported = unsupported_aggregation_owner_names(disabled_sess.context)
    assert "unconventional_engine" not in disabled_unsupported
    assert "population_manager" not in disabled_unsupported
