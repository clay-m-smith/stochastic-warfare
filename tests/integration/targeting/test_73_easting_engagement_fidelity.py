"""Production-path tests for M1A1/M3A2 thermal sights, tactical heading, and 73 Easting."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.events import Event
from stochastic_warfare.detection.sensor_roles import SensorModeledRole
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.loadout_contracts import ResolutionDisposition
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import CampaignScenarioConfig
from stochastic_warfare.simulation.tactical_targeting import (
    FireControlSource,
    TargetingDisposition,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
SCENARIO_73_EASTING = DATA_DIR / "scenarios/73_easting/scenario.yaml"


def _prepare_inline(config_dict: dict[str, Any], *, variant_id: str = "base") -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate(config_dict)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=variant_id, calibration_patch={}),),
        source_label=f"phase134-{variant_id}",
    )


def _mini_sandstorm_config(
    *,
    blue_unit_type: str,
    blue_position: list[float],
    red_position: list[float],
    blue_heading: float | None = None,
    red_heading: float | None = None,
    blue_advance_speed_mps: float = 0.0,
    blue_hold: bool = True,
    red_hold: bool = True,
    visibility_m: float = 800.0,
) -> dict[str, Any]:
    blue_overrides: dict[str, Any] = {"training_level": 0.85}
    if blue_heading is not None:
        blue_overrides["heading"] = blue_heading
    red_overrides: dict[str, Any] = {"training_level": 0.3}
    if red_heading is not None:
        red_overrides["heading"] = red_heading
    blue_rules: dict[str, Any] = {"hold_position": True} if blue_hold else {"advance_speed_mps": blue_advance_speed_mps}
    red_rules: dict[str, Any] = {"hold_position": True} if red_hold else {"advance_speed_mps": 2.5}
    return {
        "name": f"phase134-{blue_unit_type}-sandstorm",
        "date": "1991-02-26T16:18:00Z",
        "duration_hours": 0.25,
        "tick_duration_seconds": 5.0,
        "latitude": 30.0,
        "longitude": 47.0,
        "weather_conditions": {
            "visibility_m": visibility_m,
            "wind_speed_mps": 8.0,
            "wind_direction_deg": 270,
            "temperature_c": 18.0,
            "precipitation": "none",
            "cloud_cover": 0.3,
            "humidity": 0.25,
        },
        "sides": [
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": blue_unit_type,
                        "count": 1,
                        "position": blue_position,
                        "overrides": blue_overrides,
                    },
                ],
                "experience_level": 0.8,
                "morale_initial": "STEADY",
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 1,
                        "position": red_position,
                        "overrides": red_overrides,
                    },
                ],
                "experience_level": 0.3,
                "morale_initial": "STEADY",
            },
        ],
        "terrain": {
            "width_m": 6000,
            "height_m": 4000,
            "cell_size_m": 50.0,
            "base_elevation_m": 200.0,
            "terrain_type": "flat_desert",
        },
        "victory_conditions": [
            {"type": "force_destroyed", "side": "", "params": {"threshold": 1.0}},
            {"type": "time_expired", "side": "blue", "params": {"max_duration_s": 900}},
        ],
        "calibration_overrides": {
            "enable_obscurants": True,
            "enable_thermal_crossover": True,
            "enable_nvg_detection": True,
            "enable_ammo_gate": True,
            "thermal_contrast": 1.5,
        },
        "behavior_rules": {
            "blue": blue_rules,
            "red": red_rules,
        },
    }


def _decision_for(session: RuntimeSession, shooter_id: str) -> Any:
    picture = session.context.tactical_targeting.latest_picture("battle_0000")
    assert picture is not None
    matches = [decision for decision in picture.decisions if decision.shooter_id == shooter_id]
    assert len(matches) == 1
    return matches[0]


def _snapshot_runtime(session: RuntimeSession) -> dict[str, Any]:
    ctx = session.context
    units = sorted(
        (unit for side_units in ctx.units_by_side.values() for unit in side_units),
        key=lambda unit: unit.entity_id,
    )
    picture = ctx.tactical_targeting.latest_picture("battle_0000")
    return {
        "tick": ctx.clock.tick_count,
        "elapsed_s": float(ctx.clock.elapsed.total_seconds()),
        "units": [
            (
                u.entity_id,
                u.side,
                u.unit_type,
                u.status.name,
                round(float(u.position.easting), 9),
                round(float(u.position.northing), 9),
                round(float(u.heading), 9),
                round(float(u.fuel_remaining), 9),
            )
            for u in units
        ],
        "morale": {
            uid: state.name
            for uid, state in sorted(ctx.morale_states.items())
        },
        "decisions": (
            [
                (
                    d.shooter_id,
                    d.target_id,
                    d.disposition.name,
                    d.sensing_sensor_id,
                    d.fire_control_source.name,
                    d.fire_control_sensor_id,
                    d.weapon_id,
                )
                for d in picture.decisions
            ]
            if picture is not None
            else []
        ),
    }


def test_m1a1_gps_tis_directs_main_gun_only_and_degrades_when_offline() -> None:
    """M1A1 GPS/TIS acquires through 800 m visibility, directs 120mm only, and has offline negative control."""
    prepared = _prepare_inline(
        _mini_sandstorm_config(
            blue_unit_type="m1a1",
            blue_position=[1000.0, 2000.0, 0.0],
            red_position=[3400.0, 2000.0, 0.0],
            blue_heading=math.pi / 2.0,
            red_heading=3.0 * math.pi / 2.0,
        ),
        variant_id="m1a1-gps-tis",
    )
    session = prepared.build("m1a1-gps-tis", seed=13401, max_ticks=5)
    ctx = session.context
    m1 = ctx.units_by_side["blue"][0]

    weapons = {w.mount_id: w for w in ctx.unit_weapons[m1.entity_id]}
    assert set(weapons) == {"main_gun_120mm", "commander_hmg_50cal"}

    sensors = ctx.unit_sensor_attachments[m1.entity_id]
    thermal = [s for s in sensors if s.director_id == "gps_tis_gunner_sight"]
    assert len(thermal) == 1
    assert thermal[0].sensor_id == "thermal_sight"
    assert thermal[0].modeled_role is SensorModeledRole.GROUND_THERMAL_TARGETING
    assert thermal[0].directed_mount_ids == ("main_gun_120mm",)
    assert thermal[0].directs_weapon(weapons["main_gun_120mm"]) is True
    assert thermal[0].directs_weapon(weapons["commander_hmg_50cal"]) is False
    assert any(s.sensor_id == "vvs2_commander_viewer" and s.director_id is None for s in sensors)

    # Operational GPS/TIS acquires and engages at 2,400 m in 800 m visibility.
    session.step()
    decision = _decision_for(session, m1.entity_id)
    assert decision.engagement_solution_valid is True
    assert decision.sensing_sensor_id == "thermal_sight"
    assert decision.fire_control_source is FireControlSource.SENSOR_ATTACHMENT
    assert decision.fire_control_sensor_id == "thermal_sight"
    assert decision.weapon_id == "m256_120mm"

    # Negative control: taking GPS/TIS offline blocks acquisition at 2,400 m in 800 m visibility.
    offline_session = prepared.build("m1a1-gps-tis", seed=13401, max_ticks=5)
    m1_off = offline_session.context.units_by_side["blue"][0]
    for attachment in offline_session.context.unit_sensor_attachments[m1_off.entity_id]:
        if attachment.director_id == "gps_tis_gunner_sight":
            attachment.source_equipment.operational = False
    offline_session.step()
    offline_decision = _decision_for(offline_session, m1_off.entity_id)
    assert offline_decision.engagement_solution_valid is False
    assert offline_decision.disposition is TargetingDisposition.NO_CONTACT


def test_m3a2_bradley_isu_directs_25mm_and_tow2_preserves_store_and_isolates_coax() -> None:
    """M3A2 ISU directs 25mm and TOW-2 (preserving TOW-2 store semantics), never coax MG."""
    prepared = _prepare_inline(
        _mini_sandstorm_config(
            blue_unit_type="m3a2_bradley",
            blue_position=[1000.0, 2000.0, 0.0],
            red_position=[3400.0, 2000.0, 0.0],
            blue_heading=math.pi / 2.0,
            red_heading=3.0 * math.pi / 2.0,
        ),
        variant_id="m3a2-isu",
    )
    session = prepared.build("m3a2-isu", seed=13402, max_ticks=5)
    ctx = session.context
    bfv = ctx.units_by_side["blue"][0]

    weapons = {w.mount_id: w for w in ctx.unit_weapons[bfv.entity_id]}
    assert set(weapons) == {"main_autocannon_25mm", "atgm_tow2_launcher", "coax_mg_762mm"}

    # Carried TOW-2 store remains attached to tow2_atgm with no mount_id.
    tow_store = next(
        res
        for res in ctx.equipment_resolutions[bfv.entity_id]
        if res.source_equipment.name == "TOW-2 ATGM"
    )
    assert tow_store.disposition is ResolutionDisposition.STORE
    assert tow_store.attached_to_target_id == "tow2_atgm"
    assert tow_store.mount_id is None

    sensors = ctx.unit_sensor_attachments[bfv.entity_id]
    isu = [s for s in sensors if s.director_id == "isu_gunner_sight"]
    assert len(isu) == 1
    assert isu[0].sensor_id == "thermal_sight"
    assert isu[0].modeled_role is SensorModeledRole.GROUND_THERMAL_TARGETING
    assert isu[0].directed_mount_ids == ("atgm_tow2_launcher", "main_autocannon_25mm")
    assert isu[0].directs_weapon(weapons["atgm_tow2_launcher"]) is True
    assert isu[0].directs_weapon(weapons["main_autocannon_25mm"]) is True
    assert isu[0].directs_weapon(weapons["coax_mg_762mm"]) is False

    # Operational ISU engages T-72M at 2,400 m in 800 m visibility.
    session.step()
    decision = _decision_for(session, bfv.entity_id)
    assert decision.engagement_solution_valid is True
    assert decision.sensing_sensor_id == "thermal_sight"
    assert decision.fire_control_source is FireControlSource.SENSOR_ATTACHMENT
    assert decision.fire_control_sensor_id == "thermal_sight"
    assert decision.weapon_id in {"tow2_atgm", "m242_bushmaster"}

    # Negative control: offline ISU prevents long-range engagement in 800 m visibility.
    offline_session = prepared.build("m3a2-isu", seed=13402, max_ticks=5)
    bfv_off = offline_session.context.units_by_side["blue"][0]
    for attachment in offline_session.context.unit_sensor_attachments[bfv_off.entity_id]:
        if attachment.director_id == "isu_gunner_sight":
            attachment.source_equipment.operational = False
    offline_session.step()
    offline_decision = _decision_for(offline_session, bfv_off.entity_id)
    assert offline_decision.engagement_solution_valid is False
    assert offline_decision.disposition is TargetingDisposition.NO_CONTACT


def test_tactical_movement_updates_heading_while_holding_units_preserve_heading() -> None:
    """Advancing east rotates heading to ~pi/2 enabling 40-deg thermal FOV; holding units do not rotate."""
    # Moving case: blue starts with default heading=0.0 (north) and advances east toward red.
    moving_prepared = _prepare_inline(
        _mini_sandstorm_config(
            blue_unit_type="m1a1",
            blue_position=[1000.0, 2000.0, 0.0],
            red_position=[3400.0, 2000.0, 0.0],
            blue_heading=0.0,
            red_heading=0.0,
            blue_advance_speed_mps=5.0,
            blue_hold=False,
            red_hold=True,
        ),
        variant_id="heading-moving",
    )
    moving_session = moving_prepared.build("heading-moving", seed=13403, max_ticks=10)
    blue = moving_session.context.units_by_side["blue"][0]
    red = moving_session.context.units_by_side["red"][0]
    assert blue.heading == pytest.approx(0.0)
    assert red.heading == pytest.approx(0.0)

    # Tick 1: pre-movement heading is 0.0 (north) -> no thermal contact; movement east updates heading -> pi/2.
    moving_session.step()
    assert math.isclose(blue.heading, math.pi / 2.0, abs_tol=1e-3)
    assert red.heading == pytest.approx(0.0)  # holding red defender retains authored heading

    # Tick 2: updated east heading places red inside 40-deg GPS/TIS FOV -> valid thermal solution.
    moving_session.step()
    dec2 = _decision_for(moving_session, blue.entity_id)
    assert dec2.engagement_solution_valid is True
    assert dec2.sensing_sensor_id == "thermal_sight"
    assert dec2.fire_control_sensor_id == "thermal_sight"

    # Negative control: holding unit facing north (heading=0.0) never rotates and stays outside FOV.
    holding_prepared = _prepare_inline(
        _mini_sandstorm_config(
            blue_unit_type="m1a1",
            blue_position=[1000.0, 2000.0, 0.0],
            red_position=[3400.0, 2000.0, 0.0],
            blue_heading=0.0,
            red_heading=0.0,
            blue_hold=True,
            red_hold=True,
        ),
        variant_id="heading-holding",
    )
    holding_session = holding_prepared.build("heading-holding", seed=13403, max_ticks=5)
    blue_hold = holding_session.context.units_by_side["blue"][0]
    for _ in range(3):
        holding_session.step()
    assert blue_hold.heading == pytest.approx(0.0)
    dec_hold = _decision_for(holding_session, blue_hold.entity_id)
    assert dec_hold.engagement_solution_valid is False
    assert dec_hold.disposition is TargetingDisposition.NO_CONTACT


def test_73_easting_production_thermal_engagement_and_offline_negative_control() -> None:
    """73 Easting achieves thermal-range engagement, Iraqi armored kills, zero US losses, and natural blue victory."""
    prepared = SimulationRuntimeFactory().prepare(
        SCENARIO_73_EASTING,
        DATA_DIR,
        (AnalysisVariant(variant_id="prod", calibration_patch={}),),
    )

    # Active production run on seed 11700.
    session = prepared.build("prod", seed=11700, max_ticks=276, record_events=True)
    events: list[Event] = []
    session.context.event_bus.subscribe(Event, events.append)

    # Initial headings face opposing formations cleanly.
    assert all(
        math.isclose(u.heading, math.pi / 2.0, abs_tol=1e-6)
        for u in session.context.units_by_side["blue"]
    )
    assert all(
        math.isclose(u.heading, 3.0 * math.pi / 2.0, abs_tol=1e-6)
        for u in session.context.units_by_side["red"]
    )

    ended = False
    for _ in range(276):
        if session.step():
            ended = True
            break

    assert ended is True
    result = session.finalize()
    assert result.victory_result.game_over is True
    assert result.victory_result.winning_side == "blue"
    assert result.victory_result.condition_type == "force_destroyed"

    blue_destroyed = sum(
        1 for u in session.context.units_by_side["blue"] if u.status is UnitStatus.DESTROYED
    )
    red_tanks_destroyed = sum(
        1
        for u in session.context.units_by_side["red"]
        if u.unit_type == "t72m" and u.status is UnitStatus.DESTROYED
    )
    red_carriers_destroyed = sum(
        1
        for u in session.context.units_by_side["red"]
        if u.unit_type in {"bmp1", "bmp2"} and u.status is UnitStatus.DESTROYED
    )
    assert blue_destroyed == 0
    assert red_tanks_destroyed + red_carriers_destroyed >= 20
    assert red_tanks_destroyed > 0
    assert any(type(e).__name__ == "EngagementEvent" for e in events)
    assert any(type(e).__name__ == "UnitDestroyedEvent" for e in events)

    # Negative control: taking all Blue thermal sights offline restores 0-engagement sandstorm blindness.
    neg_session = prepared.build("prod", seed=11700, max_ticks=276, record_events=False)
    neg_events: list[Event] = []
    neg_session.context.event_bus.subscribe(Event, neg_events.append)
    for unit in neg_session.context.units_by_side["blue"]:
        for attachment in neg_session.context.unit_sensor_attachments[unit.entity_id]:
            if attachment.sensor_id == "thermal_sight":
                attachment.source_equipment.operational = False

    neg_ended = False
    for _ in range(276):
        if neg_session.step():
            neg_ended = True
            break

    assert neg_ended is False
    assert not any(type(e).__name__ == "EngagementEvent" for e in neg_events)
    assert sum(1 for u in neg_session.context.units_by_side["red"] if u.status is UnitStatus.DESTROYED) == 0


def test_73_easting_same_seed_replay_and_v119_fresh_and_inplace_checkpoint_continuation() -> None:
    """Exact same-seed replay and v119 fresh/in-place checkpoint continuation across advance and combat."""
    assert _CHECKPOINT_VERSION == 119
    prepared = SimulationRuntimeFactory().prepare(
        SCENARIO_73_EASTING,
        DATA_DIR,
        (AnalysisVariant(variant_id="replay", calibration_patch={}),),
    )

    # Control run through natural termination, capturing checkpoints mid-advance (tick 100) and mid-combat (tick 180).
    control = prepared.build("replay", seed=11700, max_ticks=276, record_events=True)
    cp_advance: bytes | None = None
    cp_combat: bytes | None = None
    snap_at_100: dict[str, Any] | None = None
    snap_at_180: dict[str, Any] | None = None
    control_end_tick = 0
    for tick in range(1, 277):
        done = control.step()
        if tick == 100:
            cp_advance = control.engine.checkpoint()
            snap_at_100 = _snapshot_runtime(control)
        if tick == 180:
            cp_combat = control.engine.checkpoint()
            snap_at_180 = _snapshot_runtime(control)
        if done:
            control_end_tick = tick
            break
    assert cp_advance is not None and snap_at_100 is not None
    assert cp_combat is not None and snap_at_180 is not None
    assert control_end_tick > 180
    control_final = _snapshot_runtime(control)
    control_result = control.finalize()

    # 1. Fresh same-seed deterministic replay.
    repeat = prepared.build("replay", seed=11700, max_ticks=276, record_events=True)
    repeat_end_tick = 0
    for tick in range(1, 277):
        if repeat.step():
            repeat_end_tick = tick
            break
    assert repeat_end_tick == control_end_tick
    assert _snapshot_runtime(repeat) == control_final
    repeat_result = repeat.finalize()
    assert repeat_result.victory_result == control_result.victory_result

    # 2. Fresh-runtime v119 continuation from mid-advance (tick 100) and mid-combat (tick 180).
    for label, cp_bytes, expected_snap, start_tick in (
        ("advance", cp_advance, snap_at_100, 100),
        ("combat", cp_combat, snap_at_180, 180),
    ):
        fresh = prepared.build("replay", seed=99999, max_ticks=276, record_events=True)
        fresh.engine.restore(cp_bytes)
        assert _snapshot_runtime(fresh) == expected_snap, label
        resumed_end_tick = start_tick
        for tick in range(start_tick + 1, 277):
            if fresh.step():
                resumed_end_tick = tick
                break
        assert resumed_end_tick == control_end_tick, label
        assert _snapshot_runtime(fresh) == control_final, label
        assert fresh.finalize().victory_result == control_result.victory_result, label

    # 3. In-place v119 restore after mutating forward past tick 100 to termination, then restoring tick 100.
    inplace = prepared.build("replay", seed=11700, max_ticks=276, record_events=True)
    for _ in range(150):
        assert inplace.step() is False
    inplace.engine.restore(cp_advance)
    assert _snapshot_runtime(inplace) == snap_at_100
    inplace_end_tick = 100
    for tick in range(101, 277):
        if inplace.step():
            inplace_end_tick = tick
            break
    assert inplace_end_tick == control_end_tick
    assert _snapshot_runtime(inplace) == control_final
    assert inplace.finalize().victory_result == control_result.victory_result
