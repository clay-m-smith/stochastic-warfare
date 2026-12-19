"""Phase 129 checkpoint/restore continuation proofs for mount-director topology.

Verifies that strict v119 checkpoints preserve authored weapon-mount and
director topology across fresh-runtime and in-place restores (including
pre- and post-checkpoint reinforcements) and fail closed atomically on
tampered topology, fingerprint mismatch, or forged cross-bound targeting
decisions.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.combat.events import AmmoExpendedEvent, EngagementEvent
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig


DATA_DIR = Path(__file__).resolve().parents[3] / "data"
VARIANT_ID = "rem042-ckpt"


def _prepare_checkpoint_scenario() -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate(
        {
            "name": "Phase 129 Mount-Director Checkpoint Continuation",
            "date": "1991-02-04T12:00:00Z",
            "duration_hours": 1.0,
            "era": "modern",
            "tick_resolution": {
                "strategic_s": 3_600.0,
                "operational_s": 300.0,
                "tactical_s": 5.0,
            },
            "weather_conditions": {
                "visibility_m": 15_000.0,
                "precipitation": "none",
                "sea_state": 2,
            },
            "terrain": {
                "width_m": 40_000.0,
                "height_m": 20_000.0,
                "cell_size_m": 100.0,
                "terrain_type": "open_ocean",
            },
            "deployment": {"mode": "manual"},
            "sides": [
                {
                    "side": "blue",
                    "units": [
                        {
                            "unit_type": "iowa_bb",
                            "count": 1,
                            "position": [2_000.0, 5_000.0, 0.0],
                        },
                    ],
                },
                {
                    "side": "red",
                    "units": [
                        {
                            "unit_type": "sovremenny",
                            "count": 1,
                            "position": [6_000.0, 5_000.0, 0.0],
                        },
                    ],
                },
            ],
            "reinforcements": [
                {
                    "side": "blue",
                    "arrival_time_s": 5.0,
                    "units": [
                        {"unit_type": "ddg51", "count": 1},
                    ],
                    "position": [2_500.0, 5_500.0, 0.0],
                },
                {
                    "side": "blue",
                    "arrival_time_s": 15.0,
                    "units": [
                        {"unit_type": "iowa_bb", "count": 1},
                    ],
                    "position": [2_500.0, 4_500.0, 0.0],
                },
            ],
            "objectives": [
                {
                    "objective_id": "obj_center",
                    "position": [20_000.0, 10_000.0],
                    "radius_m": 500.0,
                    "type": "territory",
                },
            ],
            "victory_conditions": [{"type": "time_expired"}],
            "calibration_overrides": {
                "defensive_sides": [],
                "enable_fog_of_war": False,
                "enable_sensing_aware_standoff": True,
                "target_selection_mode": "closest",
            },
        }
    )
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=VARIANT_ID),),
        source_label="rem042-checkpoint-continuation",
    )


def _build_session(prepared: PreparedScenario, *, seed: int = 4219) -> RuntimeSession:
    return prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=30,
        strict_mode=True,
        campaign_config=CampaignConfig(
            enable_strategic_movement=False,
            engagement_detection_range_m=20_000.0,
        ),
    )


def _disable_iowa_mk38(session: RuntimeSession) -> None:
    iowa = session.context.units_by_side["blue"][0]
    for item in iowa.equipment:
        if item.name == "Mk 38 GFCS with Mk 13 Fire Control Radar":
            item.operational = False


def test_fresh_and_inplace_checkpoint_continuation_preserves_mount_director_topology() -> None:
    """Fresh and in-place v119 restores match uninterrupted control byte-for-byte."""
    prepared = _prepare_checkpoint_scenario()

    # 1. Run uninterrupted control: disable initial Iowa Mk 38, step to t=10s (after 1st
    # reinforcement at t=5s, before 2nd Iowa reinforcement at t=15s), capture checkpoint,
    # then step 4 more ticks (past 2nd Iowa reinforcement arrival).
    control = _build_session(prepared, seed=4219)
    _disable_iowa_mk38(control)

    control_post_events: list[tuple[str, str, str]] = []
    control_post_ammo: list[tuple[str, str, int]] = []

    for _ in range(2):
        control.engine.step()

    checkpoint_bytes = control.engine.checkpoint()
    decoded = json.loads(checkpoint_bytes.decode("utf-8"))
    assert decoded["checkpoint_version"] == 120
    assert len(control.context.units_by_side["blue"]) == 2

    iowa0 = control.context.units_by_side["blue"][0]
    dec_before = next(
        (
            d
            for pic in control.context.tactical_targeting.latest_pictures()
            if (d := pic.decision_for(iowa0.entity_id)) is not None
        ),
        None,
    )
    assert dec_before is not None
    assert dec_before.weapon_id == "mk38_5in38"
    assert dec_before.fire_control_sensor_source_equipment_index == 9  # Mk 37 GFCS

    control.context.event_bus.subscribe(
        EngagementEvent,
        lambda e: control_post_events.append((e.attacker_id, e.target_id, e.weapon_id)),
    )
    control.context.event_bus.subscribe(
        AmmoExpendedEvent,
        lambda e: control_post_ammo.append((e.unit_id, e.ammo_type, e.quantity)),
    )
    for _ in range(4):
        control.engine.step()

    assert len(control.context.units_by_side["blue"]) == 3
    control_final_ckpt = control.engine.checkpoint()

    # 2. Fresh-runtime restore from checkpoint bytes and continue 4 ticks.
    fresh = _build_session(prepared, seed=4219)
    fresh.engine.restore(checkpoint_bytes)
    assert fresh.engine.checkpoint() == checkpoint_bytes

    fresh_post_events: list[tuple[str, str, str]] = []
    fresh_post_ammo: list[tuple[str, str, int]] = []
    fresh.context.event_bus.subscribe(
        EngagementEvent,
        lambda e: fresh_post_events.append((e.attacker_id, e.target_id, e.weapon_id)),
    )
    fresh.context.event_bus.subscribe(
        AmmoExpendedEvent,
        lambda e: fresh_post_ammo.append((e.unit_id, e.ammo_type, e.quantity)),
    )
    for _ in range(4):
        fresh.engine.step()

    assert fresh.engine.checkpoint() == control_final_ckpt
    assert fresh_post_events == control_post_events
    assert fresh_post_ammo == control_post_ammo

    # 3. In-place restore onto an already-advanced session (dirty live state & extra unit)
    # and continue 4 ticks -> must match uninterrupted control identically.
    inplace = _build_session(prepared, seed=9999)
    for _ in range(5):
        inplace.engine.step()
    assert len(inplace.context.units_by_side["blue"]) == 3
    inplace.engine.restore(checkpoint_bytes)
    assert inplace.engine.checkpoint() == checkpoint_bytes
    assert len(inplace.context.units_by_side["blue"]) == 2

    inplace_post_events: list[tuple[str, str, str]] = []
    inplace_post_ammo: list[tuple[str, str, int]] = []
    inplace.context.event_bus.subscribe(
        EngagementEvent,
        lambda e: inplace_post_events.append((e.attacker_id, e.target_id, e.weapon_id)),
    )
    inplace.context.event_bus.subscribe(
        AmmoExpendedEvent,
        lambda e: inplace_post_ammo.append((e.unit_id, e.ammo_type, e.quantity)),
    )
    for _ in range(4):
        inplace.engine.step()

    assert inplace.engine.checkpoint() == control_final_ckpt
    assert inplace_post_events == control_post_events
    assert inplace_post_ammo == control_post_ammo

    # Confirm post-checkpoint 2nd Iowa reinforcement resolved exact authored topology.
    second_iowa = inplace.context.units_by_side["blue"][2]
    assert second_iowa.unit_type == "iowa_bb"
    second_dirs = {
        s.director_id: s.directed_mount_ids
        for s in inplace.context.unit_sensor_attachments[second_iowa.entity_id]
        if s.director_id is not None
    }
    assert second_dirs == {
        "mk38_gfcs": ("main_battery_16in",),
        "mk37_gfcs": ("secondary_battery_5in",),
    }


def test_checkpoint_rejects_tampered_mount_director_topology_and_cross_binding_atomically() -> None:
    """Tampered topology, builder fingerprint, or cross-bound decision fails closed atomically."""
    prepared = _prepare_checkpoint_scenario()
    source = _build_session(prepared, seed=4220)
    source.engine.step()

    iowa = source.context.units_by_side["blue"][0]
    iowa_id = iowa.entity_id
    valid_bytes = source.engine.checkpoint()
    valid_payload: dict[str, Any] = json.loads(valid_bytes.decode("utf-8"))

    # Prepare a live target session at a distinct state to prove atomic non-mutation on failure.
    target = _build_session(prepared, seed=7777)
    target.engine.step()
    target.engine.step()
    before_bytes = target.engine.checkpoint()

    # 1. Tampered loadout_topology: forge mk37_gfcs to claim main_battery_16in.
    bad_topology = copy.deepcopy(valid_payload)
    bad_topology["context"]["loadout_topology"][iowa_id][9]["directed_mount_ids"] = [
        "main_battery_16in",
        "secondary_battery_5in",
    ]
    bad_topology["context"]["loadout_topology"][iowa_id][9]["directed_weapon_source_indexes"] = [
        0,
        1,
    ]
    with pytest.raises(ValueError, match="loadout resolution topology"):
        target.engine.restore(json.dumps(bad_topology).encode("utf-8"))
    assert target.engine.checkpoint() == before_bytes

    # 2. Tampered loadout_builder_fingerprint.
    bad_fp = copy.deepcopy(valid_payload)
    orig_fp = bad_fp["context"]["loadout_builder_fingerprint"]
    bad_fp["context"]["loadout_builder_fingerprint"] = (
        ("0" if orig_fp[0] != "0" else "1") + orig_fp[1:]
    )
    with pytest.raises(ValueError, match="fingerprint"):
        target.engine.restore(json.dumps(bad_fp).encode("utf-8"))
    assert target.engine.checkpoint() == before_bytes

    # 3. Forged cross-bound TacticalTargetingDecision inside tactical_targeting:
    # Keep loadout_topology and fingerprint untouched, but forge Iowa's valid 16-inch/50
    # decision (weapon_source_equipment_index=0) to claim Mk 37 GFCS
    # (fire_control_sensor_source_equipment_index=9, which directs ONLY 5-inch/38)!
    forged_binding = copy.deepcopy(valid_payload)
    tactical = forged_binding["context"]["tactical_targeting"]
    mutated_any = False
    for picture in tactical["latest_pictures"]:
        for decision in picture["decisions"]:
            if decision["shooter_id"] == iowa_id:
                assert decision["weapon_source_equipment_index"] == 0
                assert decision["fire_control_sensor_source_equipment_index"] == 8
                decision["fire_control_sensor_source_equipment_index"] = 9
                mutated_any = True
    assert mutated_any

    with pytest.raises(
        ValueError,
        match="disagrees with the authored weapon-mount/director topology",
    ):
        target.engine.restore(json.dumps(forged_binding).encode("utf-8"))
    assert target.engine.checkpoint() == before_bytes
