"""Production-path behavioral tests for REM-020 activity-driven logistics demand."""

from __future__ import annotations

import copy
import json
import math
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from pydantic import ValidationError

from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.unit_classes.ground import Posture
from stochastic_warfare.environment.seasons import GroundState as SeasonGroundState
from stochastic_warfare.environment.weather import ClimateZone
from stochastic_warfare.logistics.consumption import (
    ActivityLevel,
    ConsumptionEngine,
    EnvironmentConditions,
)
from stochastic_warfare.logistics.events import (
    SupplyDeliveredEvent,
    SupplyDepletedEvent,
    SupplyShortageEvent,
)
from stochastic_warfare.logistics.supply_classes import SupplyClass, SupplyItemLoader
from stochastic_warfare.simulation.aggregation import (
    AggregationConfig,
    AggregationEngine,
)
from stochastic_warfare.simulation.battle import BattleContext
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import EngineConfig
from stochastic_warfare.simulation.performance_flags import (
    UnsupportedPerformanceConfigurationError,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)
from stochastic_warfare.simulation.victory import VictoryDeclaredEvent

DATA_DIR = Path("data")
LOGISTICS_SCENARIO = Path("data/scenarios/test_campaign_logistics/scenario.yaml")

CLASS_I = int(SupplyClass.CLASS_I)
CLASS_III = int(SupplyClass.CLASS_III)
CLASS_VIII = int(SupplyClass.CLASS_VIII)
CLASS_IX = int(SupplyClass.CLASS_IX)
BLUE_UNIT = "blue_m1a2_0000"
RED_UNIT = "red_m1a2_0000"


def _item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _activity_payload(
    *,
    enabled: bool = True,
    tick_duration_seconds: float | None = 3600.0,
    tick_resolution: dict[str, float] | None = None,
    update_interval_seconds: float = 3600.0,
    blue_count: int = 1,
    red_count: int = 1,
    with_routes: bool = False,
    wide_separation: bool = False,
    victory_conditions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(
        mode="python",
    )
    payload["duration_hours"] = 48.0
    if tick_duration_seconds is not None:
        payload["tick_duration_seconds"] = tick_duration_seconds
        payload.pop("tick_resolution", None)
    else:
        payload.pop("tick_duration_seconds", None)
        if tick_resolution is not None:
            payload["tick_resolution"] = tick_resolution
    payload["victory_conditions"] = victory_conditions or []
    payload["reinforcements"] = []
    payload["sides"][0]["units"] = [{"unit_type": "m1a2", "count": blue_count}]
    payload["sides"][1]["units"] = [{"unit_type": "m1a2", "count": red_count}]
    payload["sides"][0]["depots"] = []
    payload["sides"][1]["depots"] = []
    if wide_separation:
        payload["terrain"]["width_m"] = 200_000
        payload["terrain"]["height_m"] = 20_000
        payload["deployment"] = {
            "mode": "bounding_box",
            "blue_box": {
                "x_min": 500.0,
                "y_min": 8000.0,
                "x_max": 1500.0,
                "y_max": 12000.0,
            },
            "red_box": {
                "x_min": 195_000.0,
                "y_min": 8000.0,
                "x_max": 198_000.0,
                "y_max": 12000.0,
            },
            "min_spacing_m": 100.0,
            "min_side_separation_m": 150_000.0,
        }

    if not enabled:
        payload["logistics"] = {"enabled": False}
        return payload

    unit_initial = [
        _item("CLASS_I", "water_potable", 100.0),
        _item("CLASS_I", "ration_mre", 50.0),
        _item("CLASS_III", "fuel_diesel", 1000.0),
        _item("CLASS_VIII", "medical_kit_basic", 20.0),
        _item("CLASS_IX", "spare_parts_ground", 20.0),
    ]
    unit_maximum = copy.deepcopy(unit_initial)
    unit_idle = [
        _item("CLASS_I", "water_potable", 4.0),
        _item("CLASS_I", "ration_mre", 1.0),
        _item("CLASS_III", "fuel_diesel", 40.0),
        _item("CLASS_VIII", "medical_kit_basic", 0.5),
        _item("CLASS_IX", "spare_parts_ground", 2.0),
    ]
    routes: list[dict[str, Any]] = []
    if with_routes:
        payload["sides"][0]["depots"] = [
            {
                "depot_id": "blue_depot",
                "position": [0.0, 10000.0],
                "depot_type": "DEPOT",
                "condition": 1.0,
                "capacity_tons": 500.0,
                "throughput_tons_per_hour": 100.0,
                "initial_inventory": [
                    _item("CLASS_I", "water_potable", 5000.0),
                    _item("CLASS_I", "ration_mre", 5000.0),
                    _item("CLASS_III", "fuel_diesel", 10000.0),
                    _item("CLASS_VIII", "medical_kit_basic", 500.0),
                    _item("CLASS_IX", "spare_parts_ground", 500.0),
                ],
            },
        ]
        routes = [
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
        ]

    payload["logistics"] = {
        "enabled": True,
        "update_interval_seconds": update_interval_seconds,
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m1a2",
                "initial_inventory": copy.deepcopy(unit_initial),
                "maximum_inventory": copy.deepcopy(unit_maximum),
                "idle_consumption_per_hour": copy.deepcopy(unit_idle),
            },
            {
                "side": "red",
                "unit_type": "m1a2",
                "initial_inventory": copy.deepcopy(unit_initial),
                "maximum_inventory": copy.deepcopy(unit_maximum),
                "idle_consumption_per_hour": copy.deepcopy(unit_idle),
            },
        ],
        "route_templates": routes,
    }
    return payload


def _build_session(
    payload: dict[str, Any],
    *,
    seed: int = 2020,
    max_ticks: int = 2000,
    enable_strategic_movement: bool = False,
    engagement_detection_range_m: float = 1.0,
    defensive_sides: list[str] | None = None,
    resolution_closing_range_mult: float = 0.0,
    calibration_patch: dict[str, Any] | None = None,
    aggregation_config: AggregationConfig | None = None,
) -> RuntimeSession:
    if calibration_patch:
        payload = copy.deepcopy(payload)
        payload["calibration_overrides"] = {
            **payload.get("calibration_overrides", {}),
            **calibration_patch,
        }
    config = CampaignScenarioConfig.model_validate(payload)
    prepared = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id="control"),),
    )
    session = prepared.build(
        "control",
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        strict_mode=True,
        engine_config=EngineConfig(
            max_ticks=max_ticks,
            resolution_closing_range_mult=resolution_closing_range_mult,
        ),
        campaign_config=CampaignConfig(
            engagement_detection_range_m=engagement_detection_range_m,
            enable_maintenance=False,
            enable_strategic_movement=enable_strategic_movement,
            enable_supply_network=True,
            defensive_sides=defensive_sides or [],
        ),
    )
    if aggregation_config is not None:
        ctx = session.context
        ctx.aggregation_engine = AggregationEngine(
            config=aggregation_config,
            rng=ctx.rng_manager.get_stream(ModuleId.CORE),
            event_bus=ctx.event_bus,
        )
    return session


def _qty(
    session: RuntimeSession,
    unit_id: str,
    supply_class: int,
    item_id: str,
) -> float:
    return session.context.stockpile_manager.get_unit_inventory(unit_id).available(
        supply_class,
        item_id,
    )


def _set_constant_weather(
    session: RuntimeSession,
    *,
    temperature_c: float,
    ground_state: SeasonGroundState = SeasonGroundState.DRY,
) -> None:
    """Fix weather & ground state deterministically across a tick for env controls."""
    weather = session.context.weather_engine
    seasons = session.context.seasons_engine
    assert weather is not None and seasons is not None
    weather._temperature = temperature_c
    weather.update = lambda _dt: None  # type: ignore[method-assign]
    seasons._ground_state = ground_state
    seasons.update = lambda _dt: None  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# 1. Catalog purity & enabled/disabled control
# ---------------------------------------------------------------------------


def test_consumption_result_emits_only_cataloged_items_never_ammo_generic() -> None:
    loader = SupplyItemLoader(DATA_DIR / "logistics" / "supply_items")
    loader.load_all()
    catalog_ids = set(loader.available_items())

    session = _build_session(_activity_payload(enabled=False))
    engine: ConsumptionEngine = session.context.consumption_engine
    result = engine.compute_consumption(
        personnel_count=4,
        equipment_count=1,
        base_fuel_rate_per_hour=40.0,
        activity=int(ActivityLevel.COMBAT),
        dt_hours=1.0,
        env=EnvironmentConditions(temperature_c=20.0, ground_state=0),
    )
    debited = result.as_dict()
    assert debited
    for supply_class, items in debited.items():
        for item_id in items:
            assert item_id != "ammo_generic"
            assert item_id in catalog_ids
            assert int(loader.get_definition(item_id).supply_class_enum) == supply_class


def test_enabled_vs_disabled_logistics_control_changes_inventory_and_victory() -> None:
    victory_cfg = [
        {"type": "supply_exhausted", "params": {"threshold": 0.85}},
    ]
    disabled = _build_session(
        _activity_payload(
            enabled=False,
            wide_separation=True,
            victory_conditions=victory_cfg,
        ),
        enable_strategic_movement=True,
    )
    assert disabled.context.logistics_runtime.enabled is False
    assert disabled.step() is False
    assert disabled.context.stockpile_manager.registered_unit_ids() == []
    assert disabled.context.stockpile_manager.get_supply_state(BLUE_UNIT) == 1.0

    # Enabled marching force burns fuel rapidly (4.0x) and drops below 0.85 threshold
    enabled_payload = _activity_payload(
        enabled=True,
        wide_separation=True,
        victory_conditions=victory_cfg,
    )
    # Give Blue fuel-only inventory so 40 * 4.0 = 160 L drops 1000 -> 840 (0.84 < 0.85)
    enabled_payload["logistics"]["unit_profiles"][0]["initial_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 1000.0),
    ]
    enabled_payload["logistics"]["unit_profiles"][0]["maximum_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 1000.0),
    ]
    enabled_payload["logistics"]["unit_profiles"][0]["idle_consumption_per_hour"] = [
        _item("CLASS_III", "fuel_diesel", 40.0),
    ]
    # Keep Red stationary with defensive hold so Red stays at 1.0 - 0.06 = 0.94
    enabled = _build_session(
        enabled_payload,
        enable_strategic_movement=True,
        defensive_sides=["red"],
    )
    victories: list[VictoryDeclaredEvent] = []
    enabled.context.event_bus.subscribe(VictoryDeclaredEvent, victories.append)

    assert enabled.step() is True
    assert _qty(enabled, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(840.0)
    assert enabled.context.stockpile_manager.get_supply_state(BLUE_UNIT) == pytest.approx(0.84)
    assert len(victories) == 1
    assert victories[0].condition_type == "supply_exhausted"
    assert victories[0].winning_side == "red"


# ---------------------------------------------------------------------------
# 2. Idle vs Defense vs March vs Combat & no Unit.speed guessing
# ---------------------------------------------------------------------------


def test_idle_defense_march_and_combat_debit_distinct_catalog_demand_once_per_interval() -> None:
    idle_session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=False,
    )
    assert idle_session.step() is False

    defense_session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=False,
        defensive_sides=["blue"],
    )
    assert defense_session.step() is False

    # Also verify ground Posture.DUG_IN triggers DEFENSE without defensive_sides
    dug_in_session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=False,
    )
    object.__setattr__(
        dug_in_session.context.units_by_side["blue"][0],
        "posture",
        Posture.DUG_IN,
    )
    assert dug_in_session.step() is False

    march_session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=True,
    )
    blue_march = march_session.context.units_by_side["blue"][0]
    blue_before = blue_march.position
    assert blue_march.speed == 0.0
    assert march_session.step() is False
    # Strategic movement moved Blue without updating Unit.speed; MARCH still debited!
    assert blue_march.position != blue_before
    assert blue_march.speed == 0.0
    assert march_session.engine.battle_manager.active_battles == []

    combat_session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=False,
    )
    created = combat_session.engine.battle_manager.detect_engagement(
        combat_session.context.units_by_side,
        engagement_range_m=500_000.0,
        timestamp=combat_session.context.clock.current_time,
    )
    assert len(created) == 1
    assert combat_session.step() is False

    # Verify exact doctrinally sourced rates across all catalog supply classes
    # Fuel (FM 101-10-1/2 Table 2-12): 1.0x / 1.5x / 4.0x / 5.25x of 40 L/hr
    assert 1000.0 - _qty(idle_session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(40.0)
    assert 1000.0 - _qty(defense_session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(60.0)
    assert 1000.0 - _qty(dug_in_session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(60.0)
    assert 1000.0 - _qty(march_session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(160.0)
    assert 1000.0 - _qty(combat_session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(210.0)

    # Water (TB MED 507): 1.0x / 1.0x / 1.5x / 2.0x of 4 L/hr
    assert 100.0 - _qty(idle_session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(4.0)
    assert 100.0 - _qty(defense_session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(4.0)
    assert 100.0 - _qty(march_session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(6.0)
    assert 100.0 - _qty(combat_session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(8.0)

    # Rations (ATP 4-90 App. C): constant 1.0x across activities
    for sess in (idle_session, defense_session, march_session, combat_session):
        assert 50.0 - _qty(sess, BLUE_UNIT, CLASS_I, "ration_mre") == pytest.approx(1.0)

    # Medical (Class VIII): 1.0x / 2.0x / 1.0x / 5.0x of 0.5
    assert 20.0 - _qty(idle_session, BLUE_UNIT, CLASS_VIII, "medical_kit_basic") == pytest.approx(0.5)
    assert 20.0 - _qty(defense_session, BLUE_UNIT, CLASS_VIII, "medical_kit_basic") == pytest.approx(1.0)
    assert 20.0 - _qty(march_session, BLUE_UNIT, CLASS_VIII, "medical_kit_basic") == pytest.approx(0.5)
    assert 20.0 - _qty(combat_session, BLUE_UNIT, CLASS_VIII, "medical_kit_basic") == pytest.approx(2.5)

    # Spare parts (Class IX): 1.0x / 1.25x / 1.5x / 2.5x of 2.0
    assert 20.0 - _qty(idle_session, BLUE_UNIT, CLASS_IX, "spare_parts_ground") == pytest.approx(2.0)
    assert 20.0 - _qty(defense_session, BLUE_UNIT, CLASS_IX, "spare_parts_ground") == pytest.approx(2.5)
    assert 20.0 - _qty(march_session, BLUE_UNIT, CLASS_IX, "spare_parts_ground") == pytest.approx(3.0)
    assert 20.0 - _qty(combat_session, BLUE_UNIT, CLASS_IX, "spare_parts_ground") == pytest.approx(5.0)


def test_stationary_unit_with_nonzero_unit_speed_is_not_misclassified_as_march() -> None:
    session = _build_session(_activity_payload(wide_separation=True))
    blue = session.context.units_by_side["blue"][0]
    object.__setattr__(blue, "speed", 25.0)
    assert session.step() is False
    # Zero spatial displacement => IDLE (40 L), never MARCH (160 L)
    assert 1000.0 - _qty(session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(40.0)


def test_explicit_per_activity_profile_rates_override_default_multipliers() -> None:
    payload = _activity_payload(wide_separation=True)
    blue_profile = payload["logistics"]["unit_profiles"][0]
    blue_profile["march_consumption_per_hour"] = [
        _item("CLASS_III", "fuel_diesel", 123.0),
        _item("CLASS_I", "water_potable", 7.0),
    ]
    session = _build_session(payload, enable_strategic_movement=True)
    assert session.step() is False
    assert 1000.0 - _qty(session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(123.0)
    assert 100.0 - _qty(session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(7.0)
    # Rations omitted from explicit march override -> 0 debited
    assert _qty(session, BLUE_UNIT, CLASS_I, "ration_mre") == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# 3. Multi-battle control (no double-charging & non-participant isolation)
# ---------------------------------------------------------------------------


def test_multi_battle_charges_combat_once_per_interval_and_isolates_non_participants() -> None:
    payload = _activity_payload(
        blue_count=3,
        red_count=2,
        wide_separation=True,
    )
    session = _build_session(payload, enable_strategic_movement=False)
    blue_units = session.context.units_by_side["blue"]
    red_units = session.context.units_by_side["red"]
    # Disable movement so units stay cleanly in their assigned sectors during battle
    for unit in session.context.all_units():
        object.__setattr__(unit, "max_speed", 0.0)

    # Sector A (north) & Sector B (south) separated by 50 km, plus blue_2 far rear
    blue_units[0].position = Position(10_000.0, 10_000.0, 0.0)
    red_units[0].position = Position(11_000.0, 10_000.0, 0.0)
    blue_units[1].position = Position(10_000.0, 70_000.0, 0.0)
    red_units[1].position = Position(11_000.0, 70_000.0, 0.0)
    blue_units[2].position = Position(0.0, 0.0, 0.0)
    # Sync runtime observed/boundary positions to initial test placement
    for unit in session.context.all_units():
        pos = (unit.position.easting, unit.position.northing, unit.position.altitude)
        session.context.logistics_runtime._last_observed_positions[unit.entity_id] = pos
        session.context.logistics_runtime._last_boundary_positions[unit.entity_id] = pos

    battles = session.engine.battle_manager.detect_engagement(
        {"blue": [blue_units[0]], "red": [red_units[0]]},
        engagement_range_m=5_000.0,
        timestamp=session.context.clock.current_time,
    )
    assert len(battles) == 1
    # Register a second simultaneous active battle (Sector B) with disjoint
    # participants (respecting BattleOODAExecutor's single-battle ownership).
    # Previously, the battle loop computed combat demand for ALL context units
    # once per active battle (2x charge for participants AND false combat for
    # non-participants).  REM-020 must charge battle participants ONCE and keep
    # non-participating blue_2 at IDLE.
    second_battle = BattleContext(
        battle_id="battle_sector_b",
        start_tick=0,
        start_time=session.context.clock.current_time,
        involved_sides=["blue", "red"],
        unit_ids={
            blue_units[1].entity_id,
            red_units[1].entity_id,
        },
    )
    session.engine.battle_manager._battles[second_battle.battle_id] = second_battle
    assert len(session.engine.battle_manager.active_battles) == 2

    assert session.step() is False

    # blue_0 & blue_1 participated in 2 simultaneous battles -> charged COMBAT ONCE (210 L)
    assert 1000.0 - _qty(session, blue_units[0].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    assert 1000.0 - _qty(session, blue_units[1].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    assert 1000.0 - _qty(session, red_units[0].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    assert 1000.0 - _qty(session, red_units[1].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    # blue_2 was outside both battles and stationary -> charged IDLE (40 L), NOT COMBAT
    assert 1000.0 - _qty(session, blue_units[2].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(40.0)

    # Units disabled during Tick 1 pay 0 on Tick 2, while active blue_2 pays IDLE (40 L)
    assert session.step() is False
    assert 1000.0 - _qty(session, blue_units[0].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    assert 1000.0 - _qty(session, blue_units[2].entity_id, CLASS_III, "fuel_diesel") == pytest.approx(80.0)


# ---------------------------------------------------------------------------
# 4. LOD control
# ---------------------------------------------------------------------------


def test_lod_cannot_skip_logistics_demand_and_unsupported_enable_lod_fails_closed() -> None:
    # (a) Production CampaignScenarioConfig / SimulationRuntimeFactory rejects enable_lod=True
    with pytest.raises(
        (ValidationError, UnsupportedPerformanceConfigurationError),
        match="enable_lod",
    ):
        _build_session(
            _activity_payload(wide_separation=True),
            calibration_patch={"enable_lod": True},
        )

    # (b) Supported exact performance flags produce identical logistics demand
    baseline = _build_session(_activity_payload(wide_separation=True), seed=4040)
    optimized = _build_session(
        _activity_payload(wide_separation=True),
        seed=4040,
        calibration_patch={
            "enable_detection_culling": True,
            "enable_soa": True,
            "enable_parallel_detection": True,
        },
    )
    for sess in (baseline, optimized):
        sess.engine.battle_manager.detect_engagement(
            sess.context.units_by_side,
            engagement_range_m=500_000.0,
            timestamp=sess.context.clock.current_time,
        )
        assert sess.step() is False

    assert baseline.context.stockpile_manager.get_state() == optimized.context.stockpile_manager.get_state()

    # (c) Distant battle units (195 km apart — well past legacy LOD distant
    # cutoff) still receive full COMBAT logistics demand once per interval,
    # and LogisticsRuntime never inspects BattleManager LOD tier state.
    distant_battle = _build_session(_activity_payload(wide_separation=True), seed=4040)
    for unit in distant_battle.context.all_units():
        object.__setattr__(unit, "max_speed", 0.0)
    distant_battle.engine.battle_manager.detect_engagement(
        distant_battle.context.units_by_side,
        engagement_range_m=500_000.0,
        timestamp=distant_battle.context.clock.current_time,
    )
    assert distant_battle.step() is False
    assert 1000.0 - _qty(distant_battle, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(210.0)
    assert 1000.0 - _qty(distant_battle, RED_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(210.0)


# ---------------------------------------------------------------------------
# 5. Resolution-transition & multi-resolution parity controls
# ---------------------------------------------------------------------------


def test_equal_elapsed_combat_and_defense_match_across_3600_300_and_5_second_ticks() -> None:
    # Defense parity across STRATEGIC (1x3600s), OPERATIONAL (12x300s), TACTICAL (720x5s)
    defense_states: list[dict[str, Any]] = []
    for tick_s, steps in ((3600.0, 1), (300.0, 12), (5.0, 720)):
        sess = _build_session(
            _activity_payload(tick_duration_seconds=tick_s, wide_separation=True),
            seed=5050,
            defensive_sides=["blue", "red"],
        )
        _set_constant_weather(sess, temperature_c=20.0, ground_state=SeasonGroundState.DRY)
        for _ in range(steps):
            assert sess.step() is False
        defense_states.append(sess.context.logistics_runtime.get_state())

    assert defense_states[1] == defense_states[0]
    assert defense_states[2] == defense_states[0]


def test_resolution_transition_strategic_march_to_tactical_combat_prorates_exactly() -> None:
    payload = _activity_payload(
        tick_duration_seconds=None,
        tick_resolution={
            "strategic_s": 1800.0,
            "operational_s": 300.0,
            "tactical_s": 5.0,
        },
        update_interval_seconds=3600.0,
        wide_separation=True,
    )
    session = _build_session(
        payload,
        seed=5150,
        enable_strategic_movement=True,
        engagement_detection_range_m=1.0,
    )
    _set_constant_weather(session, temperature_c=20.0, ground_state=SeasonGroundState.DRY)

    # Tick 1: 1800s STRATEGIC march (no battle yet -> accumulator = 1800s)
    assert session.step() is False
    assert session.context.clock.elapsed.total_seconds() == pytest.approx(1800.0)
    assert _qty(session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(1000.0)
    assert session.context.logistics_runtime.get_state()[
        "unit_interval_activity_seconds"
    ][BLUE_UNIT] == {"MARCH:TEMPERATE:DRY": pytest.approx(1800.0)}

    # Initiate battle at t=1800s -> engine transitions to TACTICAL (5s ticks)
    for unit in session.context.all_units():
        object.__setattr__(unit, "max_speed", 0.0)
    battles = session.engine.battle_manager.detect_engagement(
        session.context.units_by_side,
        engagement_range_m=500_000.0,
        timestamp=session.context.clock.current_time,
    )
    assert len(battles) == 1
    # Keep both units active across the 360 tactical ticks (no premature battle end)
    session.engine.battle_manager.check_battle_termination = (  # type: ignore[method-assign]
        lambda _battle, _units, **_kwargs: False
    )

    for _ in range(360):
        assert session.step() is False

    assert session.context.clock.elapsed.total_seconds() == pytest.approx(3600.0)
    # Exact 0.5 hr MARCH (0.5 * 160 = 80 L) + 0.5 hr COMBAT (0.5 * 210 = 105 L) = 185 L
    assert 1000.0 - _qty(session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(185.0)
    # Exact 0.5 hr MARCH (0.5 * 6 = 3 L) + 0.5 hr COMBAT (0.5 * 8 = 4 L) = 7 L water
    assert 100.0 - _qty(session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(7.0)
    assert session.context.logistics_runtime.elapsed_accumulator_seconds == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 6. Environment controls (temperature + ground state)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("temperature_c", "ground_state", "moving", "expected_fuel", "expected_water"),
    [
        # Temperate dry baseline
        (20.0, SeasonGroundState.DRY, False, 40.0, 4.0),
        # Hot weather doubles water (ATP 4-44 2.0x), leaves fuel unchanged
        (40.0, SeasonGroundState.DRY, False, 40.0, 8.0),
        (40.0, SeasonGroundState.DRY, True, 160.0, 12.0),
        # Cold weather increases fuel by 1.25x (ATTP 3-97.11) for IDLE and MARCH
        (-15.0, SeasonGroundState.DRY, False, 50.0, 4.0),
        (-15.0, SeasonGroundState.DRY, True, 200.0, 6.0),
        # Ground states penalize mobile MARCH fuel only; stationary IDLE unchanged
        (20.0, SeasonGroundState.WET, True, 184.0, 6.0),
        (20.0, SeasonGroundState.SATURATED, True, 288.0, 6.0),
        (20.0, SeasonGroundState.THAWING, True, 288.0, 6.0),
        (20.0, SeasonGroundState.SNOW_COVERED, True, 200.0, 6.0),
        (20.0, SeasonGroundState.FROZEN, True, 176.0, 6.0),
        (20.0, SeasonGroundState.SATURATED, False, 40.0, 4.0),
        (20.0, SeasonGroundState.SNOW_COVERED, False, 40.0, 4.0),
        # Combined cold + snow during march: 40 * 4.0 * 1.25 * 1.25 = 250 L
        (-15.0, SeasonGroundState.SNOW_COVERED, True, 250.0, 6.0),
    ],
)
def test_environment_temperature_and_ground_state_modify_production_demand(
    temperature_c: float,
    ground_state: SeasonGroundState,
    moving: bool,
    expected_fuel: float,
    expected_water: float,
) -> None:
    session = _build_session(
        _activity_payload(wide_separation=True),
        enable_strategic_movement=moving,
    )
    _set_constant_weather(
        session,
        temperature_c=temperature_c,
        ground_state=ground_state,
    )
    assert session.step() is False
    assert 1000.0 - _qty(session, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(expected_fuel)
    assert 100.0 - _qty(session, BLUE_UNIT, CLASS_I, "water_potable") == pytest.approx(expected_water)


# ---------------------------------------------------------------------------
# 7. Fresh & in-place v119 checkpoint/restore continuation
# ---------------------------------------------------------------------------


def test_mid_interval_checkpoint_fresh_and_in_place_continuation_exact_parity() -> None:
    payload = _activity_payload(
        tick_duration_seconds=900.0,
        update_interval_seconds=3600.0,
        wide_separation=True,
        with_routes=True,
    )
    # Give Blue initial deficit so resupply events also exercise on boundary commit
    payload["logistics"]["unit_profiles"][0]["initial_inventory"][2]["quantity"] = 500.0

    def _make(seed: int) -> RuntimeSession:
        sess = _build_session(payload, seed=seed, enable_strategic_movement=True)
        # Keep deterministic climate zone (ARID June -> hot >= 35 C midday) without monkeypatching
        assert sess.context.weather_engine is not None
        sess.context.weather_engine._config.climate_zone = ClimateZone.ARID
        return sess

    control = _make(seed=7070)
    control_events: list[Any] = []
    for event_cls in (SupplyDeliveredEvent, SupplyShortageEvent, SupplyDepletedEvent):
        control.context.event_bus.subscribe(event_cls, control_events.append)

    # 2 x 900s = 1800s of MARCH (mid-interval; no boundary committed yet)
    assert control.step() is False
    assert control.step() is False
    assert control.context.clock.elapsed.total_seconds() == pytest.approx(1800.0)
    assert _qty(control, BLUE_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(500.0)
    assert control_events == []

    checkpoint_bytes = control.engine.checkpoint()
    checkpoint_doc = json.loads(checkpoint_bytes.decode("utf-8"))
    assert checkpoint_doc["checkpoint_version"] == 119
    assert checkpoint_doc["context"]["logistics_runtime"]["schema_version"] == 2
    assert sum(
        checkpoint_doc["context"]["logistics_runtime"][
            "unit_interval_activity_seconds"
        ][BLUE_UNIT].values(),
    ) == pytest.approx(1800.0)

    # Continue control through 6 more ticks (t = 7200s -> 2 boundaries)
    for _ in range(6):
        assert control.step() is False
    control_final = json.loads(control.engine.checkpoint().decode("utf-8"))
    control_sig = [
        (type(e).__name__, e.timestamp.isoformat(), getattr(e, "quantity", None))
        for e in control_events
    ]
    assert control_sig  # real deliveries occurred

    # (a) Fresh RuntimeSession restore
    fresh = _make(seed=9999)
    fresh_events: list[Any] = []
    for event_cls in (SupplyDeliveredEvent, SupplyShortageEvent, SupplyDepletedEvent):
        fresh.context.event_bus.subscribe(event_cls, fresh_events.append)
    fresh.engine.restore(checkpoint_bytes)
    assert json.loads(fresh.engine.checkpoint().decode("utf-8")) == checkpoint_doc
    for _ in range(6):
        assert fresh.step() is False
    assert json.loads(fresh.engine.checkpoint().decode("utf-8")) == control_final
    assert [
        (type(e).__name__, e.timestamp.isoformat(), getattr(e, "quantity", None))
        for e in fresh_events
    ] == control_sig

    # (b) In-place restore on a session mutated well past checkpoint T
    in_place = _make(seed=7070)
    for _ in range(8):
        assert in_place.step() is False
    assert in_place.context.clock.elapsed.total_seconds() == pytest.approx(7200.0)
    in_place_events: list[Any] = []
    for event_cls in (SupplyDeliveredEvent, SupplyShortageEvent, SupplyDepletedEvent):
        in_place.context.event_bus.subscribe(event_cls, in_place_events.append)
    in_place.engine.restore(checkpoint_bytes)
    assert json.loads(in_place.engine.checkpoint().decode("utf-8")) == checkpoint_doc
    for _ in range(6):
        assert in_place.step() is False
    assert json.loads(in_place.engine.checkpoint().decode("utf-8")) == control_final
    assert [
        (type(e).__name__, e.timestamp.isoformat(), getattr(e, "quantity", None))
        for e in in_place_events
    ] == control_sig


# ---------------------------------------------------------------------------
# 8. Fail-closed negative controls (reject before mutation)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rate_field",
    [
        "idle_consumption_per_hour",
        "defense_consumption_per_hour",
        "march_consumption_per_hour",
        "combat_consumption_per_hour",
    ],
)
def test_uncataloged_ammo_generic_in_any_activity_rate_fails_at_loader(
    rate_field: str,
) -> None:
    payload = _activity_payload(wide_separation=True)
    profile = payload["logistics"]["unit_profiles"][0]
    ammo_entry = _item("CLASS_V", "ammo_generic", 5.0)
    profile["maximum_inventory"].append(ammo_entry)
    profile[rate_field] = [ammo_entry]

    with pytest.raises(ValueError, match="ammo_generic"):
        _build_session(payload)


def test_runtime_update_rejects_invalid_inputs_without_mutation() -> None:
    session = _build_session(_activity_payload(wide_separation=True))
    runtime = session.context.logistics_runtime
    before = copy.deepcopy(runtime.get_state())
    t1 = session.context.clock.current_time + timedelta(hours=1)

    with pytest.raises(ValueError, match="activity"):
        runtime.update(
            dt_seconds=3600.0,
            interval_end=t1,
            interval_end_elapsed_seconds=3600.0,
            units=session.context.all_units(),
            unit_activities={BLUE_UNIT: 99},
        )
    assert runtime.get_state() == before

    with pytest.raises(ValueError, match="unregistered unit"):
        runtime.update(
            dt_seconds=3600.0,
            interval_end=t1,
            interval_end_elapsed_seconds=3600.0,
            units=session.context.all_units(),
            unit_activities={"ghost_unit": ActivityLevel.COMBAT},
        )
    assert runtime.get_state() == before

    with pytest.raises(ValueError, match="ground state"):
        runtime.update(
            dt_seconds=3600.0,
            interval_end=t1,
            interval_end_elapsed_seconds=3600.0,
            units=session.context.all_units(),
            ground_state="LAVA",
        )
    assert runtime.get_state() == before

    with pytest.raises(ValueError, match="temperature_c"):
        runtime.update(
            dt_seconds=3600.0,
            interval_end=t1,
            interval_end_elapsed_seconds=3600.0,
            units=session.context.all_units(),
            temperature_c=math.nan,
        )
    assert runtime.get_state() == before


@pytest.mark.parametrize(
    ("corruption", "match"),
    [
        ("schema_version", r"schema_version"),
        ("unknown_regime_activity", r"Unknown activity"),
        ("duration_mismatch", r"open-interval activity duration"),
        ("consumption_config_drift", r"consumption config differs"),
        ("observed_position_drift", r"observed position disagrees"),
    ],
)
def test_corrupt_rem020_checkpoint_state_rejected_atomically(
    corruption: str,
    match: str,
) -> None:
    payload = _activity_payload(
        tick_duration_seconds=900.0,
        wide_separation=True,
    )
    source = _build_session(payload, seed=8080, enable_strategic_movement=True)
    if corruption != "observed_position_drift":
        assert source.step() is False
    invalid = source.engine.get_state()
    runtime = invalid["context"]["logistics_runtime"]

    if corruption == "schema_version":
        runtime["schema_version"] = 1
    elif corruption == "unknown_regime_activity":
        runtime["unit_interval_activity_seconds"][BLUE_UNIT] = {
            "FLYING:TEMPERATE:DRY": 900.0,
        }
    elif corruption == "duration_mismatch":
        runtime["unit_interval_activity_seconds"][BLUE_UNIT] = {
            "MARCH:TEMPERATE:DRY": 450.0,
        }
    elif corruption == "consumption_config_drift":
        runtime["consumption_config"]["march_fuel_multiplier"] = 99.0
    elif corruption == "observed_position_drift":
        runtime["last_observed_positions"][BLUE_UNIT][0] += 50.0

    target = _build_session(payload, seed=8081)
    before = target.engine.checkpoint()
    with pytest.raises(ValueError, match=match):
        target.engine.set_state(invalid)
    assert target.engine.checkpoint() == before


# ---------------------------------------------------------------------------
# 9. Determinism & zero logistics RNG consumption
# ---------------------------------------------------------------------------


def test_deterministic_replay_and_zero_logistics_rng_consumption() -> None:
    payload = _activity_payload(
        tick_duration_seconds=900.0,
        wide_separation=True,
        with_routes=True,
    )
    payload["logistics"]["unit_profiles"][0]["initial_inventory"][2]["quantity"] = 600.0

    def run_once() -> tuple[bytes, dict[str, Any]]:
        sess = _build_session(payload, seed=9090, enable_strategic_movement=True)
        stream = sess.context.rng_manager.get_stream(ModuleId.LOGISTICS)
        rng_before = copy.deepcopy(stream.bit_generator.state)
        for _ in range(8):
            assert sess.step() is False
        assert stream.bit_generator.state == rng_before
        return sess.engine.checkpoint(), sess.context.stockpile_manager.get_state()

    first_ckpt, first_stock = run_once()
    second_ckpt, second_stock = run_once()
    assert first_ckpt == second_ckpt
    assert first_stock == second_stock


# ---------------------------------------------------------------------------
# 10. REM-016 / REM-020 aggregation + activity-demand reconciliation
# ---------------------------------------------------------------------------


def test_mid_tick_strategic_march_aggregation_charges_proxy_and_roundtrips_checkpoint() -> None:
    """Mid-tick aggregation after strategic march charges MARCH on proxy & non-aggregated units."""
    payload = _activity_payload(
        tick_duration_seconds=3600.0,
        blue_count=2,
        red_count=1,
        wide_separation=True,
    )
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=10_000.0,
        disaggregate_distance_m=5_000.0,
        min_units_to_aggregate=2,
    )
    session = _build_session(
        payload,
        seed=9101,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    # Tick 1 moves all units strategically, aggregates blue_0 + blue_1 into agg_0000
    # mid-tick before Step 5a, and then settles Step 5a logistics demand.
    assert session.step() is False
    agg_ids = sorted(session.context.aggregation_engine.active_aggregates)
    assert agg_ids == ["agg_0000"]

    # Both the newly created aggregate proxy and the moving non-aggregated red unit
    # must be charged 1h MARCH diesel (40 * 4.0 = 160 L -> 840 L remaining).
    assert _qty(session, "agg_0000", CLASS_III, "fuel_diesel") == pytest.approx(840.0)
    assert _qty(session, RED_UNIT, CLASS_III, "fuel_diesel") == pytest.approx(840.0)

    ckpt_t1 = session.engine.checkpoint()
    resumed = _build_session(
        payload,
        seed=9101,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    resumed.engine.restore(ckpt_t1)
    assert resumed.engine.checkpoint() == ckpt_t1

    # Corrupt archived constituent schema v2 activity bucket -> atomic rejection.
    corrupted = copy.deepcopy(session.engine.get_state())
    corrupted["context"]["aggregation_engine"]["aggregates"]["agg_0000"]["snapshots"][0][
        "supply_inventory"
    ]["logistics_runtime"]["interval_activity_seconds"] = {"FLYING:TEMPERATE:DRY": 60.0}
    before_corrupt = resumed.engine.checkpoint()
    with pytest.raises(ValueError, match="Unknown activity"):
        resumed.engine.set_state(corrupted)
    assert resumed.engine.checkpoint() == before_corrupt

    # Corrupt archived constituent accounting time < eligibility -> atomic rejection.
    corrupted_time = copy.deepcopy(session.engine.get_state())
    corrupted_time["context"]["aggregation_engine"]["aggregates"]["agg_0000"]["snapshots"][0][
        "supply_inventory"
    ]["logistics_runtime"]["eligible_from_seconds"] = 7200.0
    corrupted_time["context"]["aggregation_engine"]["aggregates"]["agg_0000"]["snapshots"][0][
        "supply_inventory"
    ]["logistics_runtime"]["last_accounted_seconds"] = 3600.0
    with pytest.raises(ValueError, match="precedes eligible_from_seconds"):
        resumed.engine.set_state(corrupted_time)
    assert resumed.engine.checkpoint() == before_corrupt

    # Continuation after restore matches uninterrupted run bit-for-bit.
    assert session.step() is False
    assert resumed.step() is False
    assert _qty(session, "agg_0000", CLASS_III, "fuel_diesel") == pytest.approx(680.0)
    assert resumed.engine.checkpoint() == session.engine.checkpoint()


def test_mid_interval_disaggregation_inherits_proxy_open_activity_without_drop() -> None:
    """Mid-interval disaggregation transfers accrued proxy activity with zero dropped demand."""
    payload = _activity_payload(
        tick_duration_seconds=900.0,
        update_interval_seconds=3600.0,
        blue_count=2,
        red_count=1,
        wide_separation=True,
    )
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
    agg_cfg = AggregationConfig(
        enable_aggregation=False,
        aggregation_distance_m=50.0,
        disaggregate_distance_m=10.0,
        min_units_to_aggregate=2,
    )
    session = _build_session(
        payload,
        seed=9102,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    blue_ids = [u.entity_id for u in session.context.units_by_side["blue"]]
    agg = session.context.aggregation_engine.aggregate(blue_ids, session.context)
    assert agg is not None

    # Accrue 1800s (half a 3600s quantum) of MARCH on the aggregate proxy.
    for _ in range(2):
        assert session.step() is False
    lr_mid = session.context.logistics_runtime.get_state()
    assert lr_mid["elapsed_accumulator_seconds"] == pytest.approx(1800.0)
    assert lr_mid["unit_interval_activity_seconds"][agg.aggregate_id] == {
        "MARCH:TEMPERATE:DRY": pytest.approx(1800.0),
    }

    # Disaggregate mid-interval; restored constituents inherit the proxy's 1800s MARCH.
    assert session.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        session.context,
    ) == blue_ids
    lr_after_disagg = session.context.logistics_runtime.get_state()
    for uid in blue_ids:
        assert lr_after_disagg["unit_interval_activity_seconds"][uid] == {
            "MARCH:TEMPERATE:DRY": pytest.approx(1800.0),
        }

    # Checkpoint mid-interval after disaggregation, restore, and finish the 3600s quantum.
    ckpt_mid = session.engine.checkpoint()
    resumed = _build_session(
        payload,
        seed=9102,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    resumed.engine.restore(ckpt_mid)
    assert resumed.engine.checkpoint() == ckpt_mid

    for _ in range(2):
        assert session.step() is False
        assert resumed.step() is False

    # Full 3600s MARCH settled (1800s proxy + 1800s restored constituents = 160 L diesel).
    for uid in blue_ids:
        assert _qty(session, uid, CLASS_III, "fuel_diesel") == pytest.approx(840.0)
        assert _qty(resumed, uid, CLASS_III, "fuel_diesel") == pytest.approx(840.0)
    assert resumed.engine.checkpoint() == session.engine.checkpoint()


def test_mid_tick_automatic_disaggregation_syncs_march_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Engine auto-disaggregation mid-tick propagates active status and march displacement."""
    payload = _activity_payload(
        tick_duration_seconds=3600.0,
        blue_count=2,
        red_count=1,
        wide_separation=True,
    )
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
    payload["sides"][0]["units"] = [
        {"unit_type": "m1a2", "count": 2, "position": [10_000.0, 10_000.0]},
    ]
    payload["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 1, "position": [190_000.0, 10_000.0]},
    ]
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=150_000.0,
        disaggregate_distance_m=120_000.0,
        min_units_to_aggregate=2,
    )
    session = _build_session(
        payload,
        seed=9103,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    ctx = session.context
    agg_pair = [u.entity_id for u in ctx.units_by_side["blue"]]
    agg = ctx.aggregation_engine.aggregate(agg_pair, ctx)
    assert agg is not None
    # Supply a nearby battle centroid during a STRATEGIC tick so Step 3 runs
    # update_strategic -> sync_proxy_positions -> _disaggregate_with_logistics_sync
    # -> Step 5a logistics_runtime.update() in one production tick.
    monkeypatch.setattr(
        session.engine,
        "_compute_battle_positions",
        lambda _ctx: [Position(50_000.0, 10_000.0, 0.0)],
    )

    assert session.step() is False
    # Automatic mid-tick disaggregation restored blue_0 and blue_1 before Step 5a,
    # and both must receive full 1h MARCH fuel demand (40 * 4.0 = 160 L -> 840 L).
    assert ctx.aggregation_engine.active_aggregates == {}
    for uid in agg_pair:
        assert _qty(session, uid, CLASS_III, "fuel_diesel") == pytest.approx(840.0)

    ckpt = session.engine.checkpoint()
    resumed = _build_session(
        payload,
        seed=9103,
        enable_strategic_movement=True,
        aggregation_config=agg_cfg,
    )
    resumed.engine.restore(ckpt)
    assert resumed.engine.checkpoint() == ckpt
