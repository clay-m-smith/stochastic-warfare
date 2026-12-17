"""Production-path behavioral tests for REM-021 Class III/V & live fuel/ammo authority."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from api.run_manager import RunManager
from stochastic_warfare.core.rng import ModuleId
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.simulation.aggregation import AggregationConfig, AggregationEngine
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION, EngineConfig
from stochastic_warfare.simulation.movement_diagnostics import MovementReason
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    ScenarioReferenceError,
    load_campaign_scenario_config,
)
from stochastic_warfare.combat.events import TimeOnTargetMissionEvent
from stochastic_warfare.simulation.victory import VictoryDeclaredEvent

DATA_DIR = Path("data")
LOGISTICS_SCENARIO = Path("data/scenarios/test_campaign_logistics/scenario.yaml")
TOT_SCENARIO = Path("data/scenarios/time_on_target_validation/scenario.yaml")

CLASS_III = int(SupplyClass.CLASS_III)
CLASS_V = int(SupplyClass.CLASS_V)
BLUE_UNIT = "blue_m1a2_0000"
RED_UNIT = "red_m1a2_0000"
M829 = "m829a3_apfsds"
M829_MASS_KG = 8.9  # data/ammunition/tank/m829a3_apfsds.yaml


def _item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _fuel_ammo_payload(
    *,
    enabled: bool = True,
    blue_count: int = 1,
    initial_fuel: float = 1000.0,
    max_fuel: float = 1000.0,
    idle_fuel_per_hour: float = 40.0,
    initial_ammo: float | None = 2.0,
    max_ammo: float | None = 10.0,
    depot_fuel: float = 5000.0,
    depot_ammo: float = 100.0,
    with_depot: bool = True,
    route_capacity_tons_per_hour: float = 100.0,
    depot_throughput_tons_per_hour: float = 100.0,
    tick_duration_seconds: float = 5.0,
    update_interval_seconds: float = 3600.0,
    blue_position: list[float] | None = None,
    red_position: list[float] | None = None,
    victory_conditions: list[dict[str, Any]] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
    reinforcements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(mode="python")
    payload["duration_hours"] = 24.0
    payload["tick_duration_seconds"] = tick_duration_seconds
    payload.pop("tick_resolution", None)
    payload["reinforcements"] = reinforcements or []
    payload["victory_conditions"] = victory_conditions or []
    payload["deployment"] = {"mode": "legacy"}
    payload["terrain"]["width_m"] = 40_000
    payload["terrain"]["height_m"] = 20_000
    payload["calibration_overrides"] = {
        "hit_probability_modifier": 1.0,
        "target_size_modifier": 1.0,
        "enable_fuel_consumption": True,
        "enable_ammo_gate": True,
        "visibility_m": 10_000.0,
        **(calibration_overrides or {}),
    }

    blue_unit_cfg: dict[str, Any] = {"unit_type": "m1a2", "count": blue_count}
    if blue_position is not None:
        blue_unit_cfg["position"] = blue_position
    red_unit_cfg: dict[str, Any] = {"unit_type": "m1a2", "count": 1}
    if red_position is not None:
        red_unit_cfg["position"] = red_position

    payload["sides"][0]["units"] = [blue_unit_cfg]
    payload["sides"][1]["units"] = [red_unit_cfg]
    payload["sides"][0]["depots"] = []
    payload["sides"][1]["depots"] = []

    if not enabled:
        payload["logistics"] = {"enabled": False}
        return payload

    blue_initial = []
    blue_max = [_item("CLASS_III", "fuel_diesel", max_fuel)]
    if initial_fuel > 0.0:
        blue_initial.append(_item("CLASS_III", "fuel_diesel", initial_fuel))
    if max_ammo is not None:
        blue_max.append(_item("CLASS_V", M829, max_ammo))
        if initial_ammo is not None and initial_ammo > 0.0:
            blue_initial.append(_item("CLASS_V", M829, initial_ammo))

    blue_idle = (
        [_item("CLASS_III", "fuel_diesel", idle_fuel_per_hour)]
        if idle_fuel_per_hour > 0.0
        else []
    )
    red_max = [_item("CLASS_III", "fuel_diesel", max_fuel)]
    red_initial = [_item("CLASS_III", "fuel_diesel", max_fuel)]
    if max_ammo is not None:
        red_max.append(_item("CLASS_V", M829, max_ammo))
        red_initial.append(_item("CLASS_V", M829, max_ammo))

    routes: list[dict[str, Any]] = []
    if with_depot:
        depot_inv = []
        if depot_fuel > 0.0:
            depot_inv.append(_item("CLASS_III", "fuel_diesel", depot_fuel))
        if max_ammo is not None and depot_ammo > 0.0:
            depot_inv.append(_item("CLASS_V", M829, depot_ammo))
        payload["sides"][0]["depots"] = [
            {
                "depot_id": "blue_depot",
                "position": [500.0, 10_000.0],
                "depot_type": "DEPOT",
                "condition": 1.0,
                "capacity_tons": 500.0,
                "throughput_tons_per_hour": depot_throughput_tons_per_hour,
                "initial_inventory": depot_inv,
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
                "capacity_tons_per_hour": route_capacity_tons_per_hour,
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
                "initial_inventory": blue_initial,
                "maximum_inventory": blue_max,
                "idle_consumption_per_hour": blue_idle,
            },
            {
                "side": "red",
                "unit_type": "m1a2",
                "initial_inventory": red_initial,
                "maximum_inventory": red_max,
                "idle_consumption_per_hour": copy.deepcopy(blue_idle),
            },
        ],
        "route_templates": routes,
    }
    return payload


def _build_session(
    payload: dict[str, Any],
    *,
    seed: int = 2101,
    max_ticks: int = 500,
    enable_strategic_movement: bool = False,
    engagement_detection_range_m: float = 10_000.0,
    defensive_sides: list[str] | None = None,
) -> RuntimeSession:
    config = CampaignScenarioConfig.model_validate(payload)
    prepared = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id="control"),),
    )
    return prepared.build(
        "control",
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        strict_mode=True,
        engine_config=EngineConfig(
            max_ticks=max_ticks,
            resolution_closing_range_mult=0.0,
        ),
        campaign_config=CampaignConfig(
            engagement_detection_range_m=engagement_detection_range_m,
            enable_maintenance=False,
            enable_strategic_movement=enable_strategic_movement,
            enable_supply_network=True,
            defensive_sides=defensive_sides or [],
        ),
    )


def _main_gun(session: RuntimeSession, unit_id: str = BLUE_UNIT) -> Any:
    return next(
        att.weapon
        for att in session.context.unit_weapons[unit_id]
        if att.weapon.weapon_id == "m256_120mm"
    )


def _unit_frame(session: RuntimeSession, tick: int, unit_id: str = BLUE_UNIT) -> dict[str, Any]:
    ctx = session.context
    frame = RunManager._capture_frame(tick=tick, ctx=ctx, unit_weapons=ctx.unit_weapons)
    return next(u for u in frame["units"] if u["id"] == unit_id)


def test_initial_class_iii_and_class_v_sync_enabled_vs_disabled_control() -> None:
    """Enabled Class III/V syncs live fuel, magazines, supply_state, and API fp/ap vs disabled control."""
    disabled_payload = _fuel_ammo_payload(
        enabled=False,
        blue_position=[1000.0, 10_000.0],
        red_position=[20_000.0, 10_000.0],
    )
    disabled_session = _build_session(disabled_payload, engagement_detection_range_m=1.0)
    disabled_blue = disabled_session.context.units_by_side["blue"][0]
    assert disabled_blue.fuel_remaining == pytest.approx(1.0)
    assert _main_gun(disabled_session).ammo_state.available(M829) == 42
    disabled_frame = _unit_frame(disabled_session, 0)
    assert disabled_frame["fp"] == pytest.approx(1.0)
    assert disabled_frame["ap"] == pytest.approx(1.0)

    enabled_payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=250.0,
        max_fuel=1000.0,
        initial_ammo=3.0,
        max_ammo=10.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[20_000.0, 10_000.0],
    )
    session = _build_session(enabled_payload, engagement_detection_range_m=1.0)
    ctx = session.context
    blue = ctx.units_by_side["blue"][0]

    assert blue.fuel_remaining == pytest.approx(0.25)
    main_gun = _main_gun(session)
    assert main_gun.ammo_state.available(M829) == 3
    assert main_gun.ammo_state.available("m830a1_heat_mp") == 0
    assert main_gun.ammo_state.available("m1028_canister") == 0
    coax = next(
        att.weapon for att in ctx.unit_weapons[BLUE_UNIT] if att.weapon.weapon_id == "m2hb_50cal"
    )
    assert coax.ammo_state.available("50bmg_m2_ap") == 0
    assert ctx.stockpile_manager.get_supply_state(BLUE_UNIT) == pytest.approx(
        (0.25 * 2.0 + 0.30 * 3.0) / 5.0,
    )

    blue_frame = _unit_frame(session, 0)
    assert blue_frame["fp"] == pytest.approx(0.25)
    assert blue_frame["ap"] == pytest.approx(0.30)


def test_fail_closed_catalog_capacity_and_rate_rejections() -> None:
    """Over-capacity Class V, incompatible ammo, DEW Class V, time-rate Class V, and excess naval fuel fail closed."""
    # 1. Class V max > physical magazine_capacity (m256_120mm has 42 rounds).
    over_mag = _fuel_ammo_payload(initial_ammo=42.0, max_ammo=43.0, with_depot=False)
    with pytest.raises(ValueError, match="exceeding physical weapon magazine capacity"):
        _build_session(over_mag, engagement_detection_range_m=1.0)

    # 2. Incompatible Class V munition on tank (155mm artillery shell).
    incompat = _fuel_ammo_payload(initial_ammo=None, max_ammo=None, with_depot=False)
    incompat["logistics"]["unit_profiles"][0]["maximum_inventory"].append(
        _item("CLASS_V", "m982_excalibur", 4.0),
    )
    incompat["logistics"]["unit_profiles"][0]["initial_inventory"].append(
        _item("CLASS_V", "m982_excalibur", 2.0),
    )
    with pytest.raises(ValueError, match="not compatible with any physical weapon"):
        _build_session(incompat, engagement_detection_range_m=1.0)

    # 3. Directed-energy charge (mass_kg == 0) cannot be declared as Class V.
    dew_payload = _fuel_ammo_payload(initial_ammo=None, max_ammo=None, with_depot=False)
    dew_payload["logistics"]["unit_profiles"][0]["maximum_inventory"].append(
        _item("CLASS_V", "dew_100kw_charge", 5.0),
    )
    with pytest.raises(ScenarioReferenceError, match="unknown supply item 'dew_100kw_charge'"):
        _build_session(dew_payload, engagement_detection_range_m=1.0)

    # 4. Class V in time-based *_consumption_per_hour rate is rejected.
    rate_payload = _fuel_ammo_payload(initial_ammo=2.0, max_ammo=10.0, with_depot=False)
    rate_payload["logistics"]["unit_profiles"][0]["combat_consumption_per_hour"] = [
        _item("CLASS_V", M829, 2.0),
    ]
    with pytest.raises(ValueError, match="CLASS_V"):
        _build_session(rate_payload, engagement_detection_range_m=1.0)

    # 5. NavalUnit physical fuel_capacity enforcement (ddg51 fuel_capacity = 600.0 t;
    #    fuel_diesel density = 0.85 kg/L from data/logistics/supply_items/class_iii.yaml).
    naval_over = _fuel_ammo_payload(
        initial_fuel=350_000.0,
        max_fuel=720_000.0,  # 720,000 * 0.85 / 1000 = 612.0 t > 600.0 t
        idle_fuel_per_hour=0.0,
        initial_ammo=None,
        max_ammo=None,
        with_depot=False,
        blue_position=[1000.0, 10_000.0],
        red_position=[20_000.0, 10_000.0],
    )
    naval_over["sides"][0]["units"] = [{"unit_type": "ddg51", "count": 1, "position": [1000.0, 10_000.0]}]
    naval_over["logistics"]["unit_profiles"][0]["unit_type"] = "ddg51"
    with pytest.raises(ValueError, match="exceeds physical unit fuel_capacity"):
        _build_session(naval_over, engagement_detection_range_m=1.0)

    # Within 600.0 t (700,000 L * 0.85 / 1000 = 595.0 t <= 600.0 t) succeeds & syncs fuel_remaining.
    naval_ok = copy.deepcopy(naval_over)
    naval_ok["logistics"]["unit_profiles"][0]["maximum_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 700_000.0),
    ]
    naval_ok["logistics"]["unit_profiles"][0]["initial_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 350_000.0),
    ]
    naval_session = _build_session(naval_ok, engagement_detection_range_m=1.0)
    ddg = naval_session.context.units_by_side["blue"][0]
    assert ddg.fuel_remaining == pytest.approx(0.5)


def test_movement_fuel_burn_conserves_stockpile_and_depot_delivery_restores_mobility() -> None:
    """Tactical movement debits Class III conservatively; zero fuel halts movement; depot delivery restores mobility."""
    # Part A: Exact tactical movement fuel burn conservation (zero idle burn so movement burn is isolated).
    burn_payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=500.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=0.0,
        initial_ammo=None,
        max_ammo=None,
        with_depot=False,
        tick_duration_seconds=5.0,
        update_interval_seconds=3600.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[8000.0, 10_000.0],
        calibration_overrides={
            "enable_fuel_consumption": True,
            "defensive_sides": ["red"],
        },
    )
    burn_session = _build_session(burn_payload, engagement_detection_range_m=10_000.0)
    burn_ctx = burn_session.context
    burn_blue = burn_ctx.units_by_side["blue"][0]
    burn_session.engine.battle_manager.detect_engagement(
        burn_ctx.units_by_side,
        engagement_range_m=10_000.0,
        timestamp=burn_ctx.clock.current_time,
    )
    fuel_before = burn_ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_III, "fuel_diesel")
    pos_before = burn_blue.position
    assert burn_session.step() is False
    assert burn_blue.position != pos_before
    fuel_after = burn_ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_III, "fuel_diesel")
    assert fuel_after < fuel_before
    assert burn_blue.fuel_remaining == pytest.approx(fuel_after / 1000.0, abs=1e-9)
    assert _unit_frame(burn_session, 1)["fp"] == pytest.approx(round(fuel_after / 1000.0, 2))

    # Part B: Exhaustion -> RESOURCE_BLOCKED -> depot delivery -> exact conservation & mobility restored.
    payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=10.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=20.0,
        initial_ammo=None,
        max_ammo=None,
        depot_fuel=5000.0,
        with_depot=True,
        tick_duration_seconds=3600.0,
        update_interval_seconds=3600.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[8000.0, 10_000.0],
        calibration_overrides={
            "enable_fuel_consumption": True,
            "defensive_sides": ["red"],
        },
    )
    payload["logistics"]["route_templates"][0]["condition"] = 0.0
    payload["logistics"]["unit_profiles"][0]["combat_consumption_per_hour"] = [
        _item("CLASS_III", "fuel_diesel", 20.0),
    ]
    session = _build_session(payload, engagement_detection_range_m=1.0)
    ctx = session.context
    blue = ctx.units_by_side["blue"][0]
    assert blue.fuel_remaining == pytest.approx(0.01)

    assert session.step() is False
    assert ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_III, "fuel_diesel") == pytest.approx(0.0)
    assert blue.fuel_remaining == pytest.approx(0.0)
    assert _unit_frame(session, 1)["fp"] == pytest.approx(0.0)

    session.engine.battle_manager.detect_engagement(
        ctx.units_by_side,
        engagement_range_m=10_000.0,
        timestamp=ctx.clock.current_time,
    )
    pos_before_blocked = blue.position
    assert session.step() is False
    assert blue.position == pos_before_blocked
    assert ctx.movement_diagnostics.get_unit(BLUE_UNIT).final_reason is MovementReason.RESOURCE_BLOCKED

    # Re-open route -> depot delivers fuel; verify exact world conservation (delivery - 20 L interval burn).
    depot_before = ctx.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_III, "fuel_diesel")
    ctx.supply_network_engine.update_route_condition(f"blue_supply:{BLUE_UNIT}", 1.0)
    assert session.step() is False
    depot_after = ctx.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_III, "fuel_diesel")
    unit_after = ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_III, "fuel_diesel")
    delivered = depot_before - depot_after
    assert delivered == pytest.approx(1000.0)
    assert unit_after == pytest.approx(1000.0 - 20.0)
    assert blue.fuel_remaining == pytest.approx(unit_after / 1000.0)
    assert _unit_frame(session, 3)["fp"] == pytest.approx(round(unit_after / 1000.0, 2))

    pos_after_resupply = blue.position
    assert session.step() is False
    assert blue.position != pos_after_resupply


def test_firing_debits_class_v_triggers_victory_and_mass_limited_resupply_restores_firing() -> None:
    """Firing debits Class V -> supply_exhausted victory; mass-limited whole-round delivery restores firing under enable_ammo_gate."""
    # Part A: Firing 1 round exhausts Class V and triggers supply_exhausted victory.
    vic_payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=1000.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=0.0,
        initial_ammo=1.0,
        max_ammo=10.0,
        depot_fuel=0.0,
        depot_ammo=20.0,
        with_depot=True,
        tick_duration_seconds=5.0,
        update_interval_seconds=10.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[1800.0, 10_000.0],
        victory_conditions=[{"type": "supply_exhausted", "params": {"threshold": 0.5}}],
        calibration_overrides={
            "enable_ammo_gate": True,
            "enable_fuel_consumption": False,
            "hit_probability_modifier": 0.01,
            "defensive_sides": ["blue", "red"],
        },
    )
    vic_payload["logistics"]["route_templates"][0]["condition"] = 0.0
    vic_session = _build_session(vic_payload, engagement_detection_range_m=5000.0)
    vic_ctx = vic_session.context
    victories: list[VictoryDeclaredEvent] = []
    vic_ctx.event_bus.subscribe(VictoryDeclaredEvent, victories.append)

    vic_session.engine.battle_manager.detect_engagement(
        vic_ctx.units_by_side,
        engagement_range_m=5000.0,
        timestamp=vic_ctx.clock.current_time,
    )
    finished = False
    for _ in range(10):
        finished = vic_session.step()
        if finished:
            break
    assert _main_gun(vic_session).ammo_state.available(M829) == 0
    assert vic_ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_V, M829) == pytest.approx(0.0)
    assert vic_ctx.stockpile_manager.get_supply_state(BLUE_UNIT) == pytest.approx(0.4)
    assert finished is True
    assert any(v.condition_type == "supply_exhausted" for v in victories)

    # Part B: Exhaust magazine -> blocked while route closed -> mass-limited whole-round depot
    #         resupply (0.022 t in 60s -> floor(22 / 8.9) = 2 whole rounds!) -> resumes firing
    #         even with enable_ammo_gate=True!
    resupply_payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=1000.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=0.0,
        initial_ammo=1.0,
        max_ammo=10.0,
        depot_fuel=0.0,
        depot_ammo=20.0,
        with_depot=True,
        route_capacity_tons_per_hour=0.022 * 60.0,  # 0.022 t per 60s interval -> floor(22 / 8.9) = 2 shells
        depot_throughput_tons_per_hour=10.0,
        tick_duration_seconds=10.0,
        update_interval_seconds=60.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[1800.0, 10_000.0],
        victory_conditions=[],
        calibration_overrides={
            "enable_ammo_gate": True,
            "enable_fuel_consumption": False,
            "hit_probability_modifier": 0.0001,
            "defensive_sides": ["blue", "red"],
        },
    )
    # Give Red 4 tanks with 0 ammo so Red remains ACTIVE even if Blue's initial shot disables one tank.
    resupply_payload["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 4, "position": [1800.0, 10_000.0]},
    ]
    resupply_payload["logistics"]["route_templates"][0]["condition"] = 0.0
    resupply_payload["logistics"]["unit_profiles"][1]["initial_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 1000.0),
    ]
    resupply_payload["logistics"]["unit_profiles"][1]["maximum_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 1000.0),
        _item("CLASS_V", M829, 10.0),
    ]
    session = _build_session(resupply_payload, engagement_detection_range_m=5000.0)
    ctx = session.context
    gun = _main_gun(session)
    assert gun.ammo_state.available(M829) == 1
    assert _main_gun(session, RED_UNIT).ammo_state.available(M829) == 0

    session.engine.battle_manager.detect_engagement(
        ctx.units_by_side,
        engagement_range_m=5000.0,
        timestamp=ctx.clock.current_time,
    )
    # Fire the 1 initial round.
    for _ in range(5):
        session.step()
        if gun.ammo_state.available(M829) == 0:
            break
    assert gun.ammo_state.available(M829) == 0
    assert ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_V, M829) == pytest.approx(0.0)
    assert _unit_frame(session, ctx.clock.tick_count)["ap"] == pytest.approx(0.0)
    fired_at_exhaustion = gun.ammo_state.total_rounds_fired
    assert fired_at_exhaustion == 1

    # While empty, Blue cannot fire additional rounds.
    for _ in range(2):
        session.step()
    assert gun.ammo_state.total_rounds_fired == fired_at_exhaustion

    # Open mass-limited supply route and advance across the 60s logistics boundary.
    depot_before = ctx.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_V, M829)
    ctx.supply_network_engine.update_route_condition(f"blue_supply:{BLUE_UNIT}", 1.0)
    while ctx.clock.elapsed.total_seconds() < 60.0:
        session.step()
    depot_after = ctx.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_V, M829)
    delivered_rounds = depot_before - depot_after
    # Exact whole-integer delivery: floor(0.022 * 1000 / 8.9) = 2 whole shells!
    assert delivered_rounds == pytest.approx(2.0)
    unit_stock_after = ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_V, M829)
    assert unit_stock_after == pytest.approx(float(gun.ammo_state.available(M829)))
    assert unit_stock_after == pytest.approx(2.0)
    assert _unit_frame(session, ctx.clock.tick_count)["ap"] == pytest.approx(0.2)

    # Step forward so Blue fires the 2 resupplied rounds (proving enable_ammo_gate does not block!).
    for _ in range(10):
        session.step()
        if gun.ammo_state.total_rounds_fired >= fired_at_exhaustion + 2:
            break
    assert gun.ammo_state.total_rounds_fired == fired_at_exhaustion + 2
    assert gun.ammo_state.available(M829) == 0
    assert ctx.stockpile_manager.get_unit_inventory(BLUE_UNIT).available(CLASS_V, M829) == pytest.approx(0.0)
    assert depot_after + gun.ammo_state.total_rounds_fired + gun.ammo_state.available(M829) == pytest.approx(
        depot_before + fired_at_exhaustion,
    )


def test_time_on_target_scheduled_fire_enforces_and_debits_class_v() -> None:
    """TOT resolver sees Class V-synced magazines; overbooked TOT fails closed; firing debits Class V."""
    base_tot = load_campaign_scenario_config(TOT_SCENARIO).model_dump(mode="python")
    base_tot["logistics"] = {
        "enabled": True,
        "update_interval_seconds": 3600.0,
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m109a6",
                "initial_inventory": [
                    _item("CLASS_III", "fuel_diesel", 500.0),
                ],
                "maximum_inventory": [
                    _item("CLASS_III", "fuel_diesel", 500.0),
                    _item("CLASS_V", "m982_excalibur", 10.0),
                ],
                "idle_consumption_per_hour": [],
            },
            {
                "side": "red",
                "unit_type": "hemtt",
                "initial_inventory": [
                    _item("CLASS_III", "fuel_diesel", 500.0),
                ],
                "maximum_inventory": [
                    _item("CLASS_III", "fuel_diesel", 500.0),
                ],
                "idle_consumption_per_hour": [],
            },
        ],
        "route_templates": [],
    }
    # Overbooked: initial Class V has 0 rounds (omitted from initial_inventory), TOT demands 1 round -> fails closed!
    with pytest.raises(ValueError, match="ammunition|round|excalibur|magazine|available|enough"):
        _build_session(base_tot, engagement_detection_range_m=1.0)

    # Valid: give each battery 3 rounds of m982_excalibur -> TOT fires 1 round each -> 2 left in BOTH stores!
    valid_tot = copy.deepcopy(base_tot)
    valid_tot["logistics"]["unit_profiles"][0]["initial_inventory"] = [
        _item("CLASS_III", "fuel_diesel", 500.0),
        _item("CLASS_V", "m982_excalibur", 3.0),
    ]
    session = _build_session(valid_tot, engagement_detection_range_m=1.0)
    ctx = session.context
    tot_events: list[TimeOnTargetMissionEvent] = []
    ctx.event_bus.subscribe(TimeOnTargetMissionEvent, tot_events.append)

    battery_ids = [u.entity_id for u in ctx.units_by_side["blue"]]
    for bid in battery_ids:
        wpn = ctx.unit_weapons[bid][0].weapon
        assert wpn.ammo_state.available("m982_excalibur") == 3
        assert ctx.stockpile_manager.get_unit_inventory(bid).available(CLASS_V, "m982_excalibur") == pytest.approx(3.0)

    for _ in range(30):
        session.step()
        if tot_events:
            break
    assert tot_events, "Expected TimeOnTargetMissionEvent to fire"
    for bid in battery_ids:
        wpn = ctx.unit_weapons[bid][0].weapon
        assert wpn.ammo_state.available("m982_excalibur") == 2
        assert ctx.stockpile_manager.get_unit_inventory(bid).available(CLASS_V, "m982_excalibur") == pytest.approx(2.0)

    # Full v119 checkpoint round-trip succeeds cleanly after TOT fire.
    snap = copy.deepcopy(session.engine.get_state())
    fresh = _build_session(valid_tot, engagement_detection_range_m=1.0)
    fresh.engine.set_state(snap)
    for bid in battery_ids:
        assert fresh.context.unit_weapons[bid][0].weapon.ammo_state.available("m982_excalibur") == 2
        assert fresh.context.stockpile_manager.get_unit_inventory(bid).available(CLASS_V, "m982_excalibur") == pytest.approx(2.0)


def test_dynamic_reinforcement_syncs_class_iii_and_class_v_on_arrival() -> None:
    """Reinforcements arriving mid-run synchronize live fuel_remaining and magazines with Class III/V."""
    payload = _fuel_ammo_payload(
        enabled=True,
        initial_fuel=300.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=0.0,
        initial_ammo=4.0,
        max_ammo=10.0,
        with_depot=False,
        tick_duration_seconds=60.0,
        update_interval_seconds=3600.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[30_000.0, 10_000.0],
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 180.0,  # tick 3
                "units": [{"unit_type": "m1a2", "count": 1}],
                "position": [2000.0, 10_000.0],
            },
        ],
    )
    session = _build_session(payload, engagement_detection_range_m=1.0)
    ctx = session.context
    assert len(ctx.units_by_side["blue"]) == 1

    for _ in range(4):
        session.step()
    assert len(ctx.units_by_side["blue"]) == 2
    reinf = next(u for u in ctx.units_by_side["blue"] if u.entity_id != BLUE_UNIT)
    assert reinf.fuel_remaining == pytest.approx(0.30)
    assert _main_gun(session, reinf.entity_id).ammo_state.available(M829) == 4
    assert ctx.stockpile_manager.get_unit_inventory(reinf.entity_id).available(CLASS_V, M829) == pytest.approx(4.0)

    # Checkpoint round-trip validates reinforcement live fuel + magazines.
    fresh = _build_session(payload, engagement_detection_range_m=1.0)
    fresh.engine.set_state(copy.deepcopy(session.engine.get_state()))
    fresh_reinf = next(u for u in fresh.context.units_by_side["blue"] if u.entity_id == reinf.entity_id)
    assert fresh_reinf.fuel_remaining == pytest.approx(0.30)
    assert _main_gun(fresh, reinf.entity_id).ammo_state.available(M829) == 4


def test_aggregation_disaggregation_conserves_fuel_and_class_v_under_delivery_and_attrition() -> None:
    """REM-016 aggregation/disaggregation conserves Class III/V with zero N*delta fabrication and syncs live stores."""
    payload = _fuel_ammo_payload(
        enabled=True,
        blue_count=3,
        initial_fuel=300.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=0.0,
        initial_ammo=2.0,
        max_ammo=10.0,
        depot_fuel=5000.0,
        depot_ammo=100.0,
        with_depot=True,
        route_capacity_tons_per_hour=100.0,
        tick_duration_seconds=3600.0,
        update_interval_seconds=3600.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[35_000.0, 10_000.0],
    )
    for side_cfg in payload["sides"]:
        side_cfg["commander_profile"] = ""
        side_cfg["doctrine_template"] = ""
    # Sub-case A: Odd total rounds (u0=1, u1=2, u2=2 unaggregated) lossless roundtrip.
    session_a = _build_session(payload, engagement_detection_range_m=1.0)
    ctx_a = session_a.context
    agg_a = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=ctx_a.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx_a.event_bus,
    )
    ctx_a.aggregation_engine = agg_a
    u0, u1, u2 = ctx_a.units_by_side["blue"]
    # Fire 1 round on u0 via legitimate live+stockpile debit so u0=1, u1=2 (odd sum=3!).
    assert _main_gun(session_a, u0.entity_id).fire(M829, 1)
    ctx_a.logistics_runtime.consume_weapon_ammunition(
        u0.entity_id,
        ammo_id=M829,
        rounds=1,
        unit_weapons=ctx_a.unit_weapons,
        timestamp=ctx_a.clock.current_time,
    )
    # Burn a little fuel on u0 so fuel differs too (u0=200 L, u1=300 L).
    ctx_a.logistics_runtime.consume_movement_fuel(
        u0,
        fraction_burned=0.10,
        timestamp=ctx_a.clock.current_time,
    )
    agg_unit_a = agg_a.aggregate([u0.entity_id, u1.entity_id], ctx_a)
    assert agg_unit_a is not None
    assert ctx_a.stockpile_manager.get_unit_inventory(agg_unit_a.aggregate_id).available(CLASS_V, M829) == 1.0
    restored_ids_a = agg_a.disaggregate(agg_unit_a.aggregate_id, ctx_a)
    assert set(restored_ids_a) == {u0.entity_id, u1.entity_id}
    restored_map_a = {u.entity_id: u for u in ctx_a.units_by_side["blue"]}
    assert restored_map_a[u0.entity_id].fuel_remaining == pytest.approx(0.20)
    assert restored_map_a[u1.entity_id].fuel_remaining == pytest.approx(0.30)
    assert _main_gun(session_a, u0.entity_id).ammo_state.available(M829) == 1
    assert _main_gun(session_a, u1.entity_id).ammo_state.available(M829) == 2
    assert _main_gun(session_a, u2.entity_id).ammo_state.available(M829) == 2

    # Sub-case B: Depot delivers BOTH fuel AND Class V to aggregated proxy -> zero N*delta fabrication!
    session_b = _build_session(payload, engagement_detection_range_m=1.0)
    ctx_b = session_b.context
    agg_b = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=ctx_b.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx_b.event_bus,
    )
    ctx_b.aggregation_engine = agg_b
    b0, b1, b2 = ctx_b.units_by_side["blue"]
    # Differentiate initial holdings: b0 has 200 L / 1 rd, b1 has 300 L / 2 rds, b2 stays unaggregated.
    assert _main_gun(session_b, b0.entity_id).fire(M829, 1)
    ctx_b.logistics_runtime.consume_weapon_ammunition(
        b0.entity_id,
        ammo_id=M829,
        rounds=1,
        unit_weapons=ctx_b.unit_weapons,
        timestamp=ctx_b.clock.current_time,
    )
    ctx_b.logistics_runtime.consume_movement_fuel(
        b0,
        fraction_burned=0.10,
        timestamp=ctx_b.clock.current_time,
    )
    # Close b2's route so ONLY the aggregated proxy receives depot deliveries (clean conservation check!).
    ctx_b.supply_network_engine.update_route_condition(f"blue_supply:{b2.entity_id}", 0.0)
    depot_fuel_before = ctx_b.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_III, "fuel_diesel")
    depot_ammo_before = ctx_b.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_V, M829)
    world_fuel_before = depot_fuel_before + 200.0 + 300.0
    world_ammo_before = depot_ammo_before + 1.0 + 2.0

    agg_unit_b = agg_b.aggregate([b0.entity_id, b1.entity_id], ctx_b)
    assert agg_unit_b is not None
    assert session_b.step() is False  # 1-hour boundary: depot delivers fuel + Class V to proxy_b!

    depot_fuel_after = ctx_b.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_III, "fuel_diesel")
    depot_ammo_after = ctx_b.stockpile_manager.get_depot("blue_depot").inventory.available(CLASS_V, M829)
    assert depot_fuel_after < depot_fuel_before
    assert depot_ammo_after < depot_ammo_before

    restored_ids_b = agg_b.disaggregate(agg_unit_b.aggregate_id, ctx_b)
    assert set(restored_ids_b) == {b0.entity_id, b1.entity_id}
    restored_map_b = {u.entity_id: u for u in ctx_b.units_by_side["blue"]}
    b0_fuel = ctx_b.stockpile_manager.get_unit_inventory(b0.entity_id).available(CLASS_III, "fuel_diesel")
    b1_fuel = ctx_b.stockpile_manager.get_unit_inventory(b1.entity_id).available(CLASS_III, "fuel_diesel")
    b0_ammo = ctx_b.stockpile_manager.get_unit_inventory(b0.entity_id).available(CLASS_V, M829)
    b1_ammo = ctx_b.stockpile_manager.get_unit_inventory(b1.entity_id).available(CLASS_V, M829)

    # EXACT conservation: depot_before + sum_units_before == depot_after + sum_units_after!
    assert depot_fuel_after + b0_fuel + b1_fuel == pytest.approx(world_fuel_before, abs=1e-6)
    assert depot_ammo_after + b0_ammo + b1_ammo == pytest.approx(world_ammo_before, abs=1e-9)
    assert b0_ammo.is_integer() and b1_ammo.is_integer()

    # Live fuel_remaining and live magazines strictly equal StockpileManager!
    assert restored_map_b[b0.entity_id].fuel_remaining == pytest.approx(b0_fuel / 1000.0)
    assert restored_map_b[b1.entity_id].fuel_remaining == pytest.approx(b1_fuel / 1000.0)
    assert _main_gun(session_b, b0.entity_id).ammo_state.available(M829) == int(b0_ammo)
    assert _main_gun(session_b, b1.entity_id).ammo_state.available(M829) == int(b1_ammo)

    # Full v119 checkpoint round-trip passes cleanly!
    fresh_b = _build_session(payload, engagement_detection_range_m=1.0)
    fresh_b.context.aggregation_engine = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=fresh_b.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=fresh_b.context.event_bus,
    )
    fresh_b.engine.set_state(copy.deepcopy(session_b.engine.get_state()))
    assert fresh_b.engine.get_state() == session_b.engine.get_state()

    # Sub-case C: apply_aggregate_losses keeps live fuel, live magazines, and StockpileManager synced.
    session_c = _build_session(payload, engagement_detection_range_m=1.0)
    ctx_c = session_c.context
    agg_c = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=ctx_c.rng_manager.get_stream(ModuleId.CORE),
        event_bus=ctx_c.event_bus,
    )
    ctx_c.aggregation_engine = agg_c
    c0, c1, _ = ctx_c.units_by_side["blue"]
    agg_unit_c = agg_c.aggregate([c0.entity_id, c1.entity_id], ctx_c)
    assert agg_unit_c is not None
    agg_c.apply_aggregate_losses(
        agg_unit_c.aggregate_id,
        ctx_c,
        ammo_expenditure_fraction=0.5,
        supply_loss_fraction=0.25,
    )
    restored_ids_c = agg_c.disaggregate(agg_unit_c.aggregate_id, ctx_c)
    restored_map_c = {u.entity_id: u for u in ctx_c.units_by_side["blue"]}
    for uid in restored_ids_c:
        unit = restored_map_c[uid]
        stk_fuel = ctx_c.stockpile_manager.get_unit_inventory(uid).available(CLASS_III, "fuel_diesel")
        stk_ammo = ctx_c.stockpile_manager.get_unit_inventory(uid).available(CLASS_V, M829)
        assert unit.fuel_remaining == pytest.approx(stk_fuel / 1000.0)
        assert _main_gun(session_c, uid).ammo_state.available(M829) == int(stk_ammo)
        assert int(stk_ammo) == 1  # 2 * (1 - 0.5) = 1
    fresh_c = _build_session(payload, engagement_detection_range_m=1.0)
    fresh_c.context.aggregation_engine = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=fresh_c.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=fresh_c.context.event_bus,
    )
    fresh_c.engine.set_state(copy.deepcopy(session_c.engine.get_state()))
    assert fresh_c.engine.get_state() == session_c.engine.get_state()


def test_v119_checkpoint_continuation_zero_logistics_rng_and_atomic_split_brain_rejection() -> None:
    """Fresh & in-place v119 continuation are byte-exact, consume zero LOGISTICS RNG, and fail closed atomically on split-brain."""
    assert _CHECKPOINT_VERSION == 119

    payload = _fuel_ammo_payload(
        enabled=True,
        blue_count=2,
        initial_fuel=400.0,
        max_fuel=1000.0,
        idle_fuel_per_hour=10.0,
        initial_ammo=2.0,
        max_ammo=10.0,
        depot_fuel=5000.0,
        depot_ammo=40.0,
        with_depot=True,
        route_capacity_tons_per_hour=0.5,
        tick_duration_seconds=10.0,
        update_interval_seconds=60.0,
        blue_position=[1000.0, 10_000.0],
        red_position=[2200.0, 10_000.0],
        calibration_overrides={
            "enable_fuel_consumption": True,
            "enable_ammo_gate": True,
            "hit_probability_modifier": 0.001,
            "defensive_sides": ["red"],
        },
    )
    baseline = _build_session(payload, seed=2121, engagement_detection_range_m=5000.0)
    assert baseline.context.logistics_runtime.get_state()["schema_version"] == 2
    logistics_rng_before = baseline.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]

    baseline.engine.battle_manager.detect_engagement(
        baseline.context.units_by_side,
        engagement_range_m=5000.0,
        timestamp=baseline.context.clock.current_time,
    )
    # Run 5 ticks (movement burn + firing), capture midpoint v119 checkpoint, then run 10 more ticks (across 60s resupply!).
    for _ in range(5):
        baseline.step()
    midpoint = copy.deepcopy(baseline.engine.get_state())
    assert midpoint["checkpoint_version"] == 119
    for _ in range(10):
        baseline.step()
    baseline_final = copy.deepcopy(baseline.engine.get_state())

    # Zero ModuleId.LOGISTICS RNG consumption throughout!
    logistics_rng_after = baseline.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]
    assert logistics_rng_after == logistics_rng_before

    # 1. Fresh v119 restore continuation matches uninterrupted baseline byte-for-byte.
    fresh = _build_session(payload, seed=2121, engagement_detection_range_m=5000.0)
    fresh.engine.set_state(copy.deepcopy(midpoint))
    for _ in range(10):
        fresh.step()
    assert fresh.engine.get_state() == baseline_final

    # 2. In-place v119 restore (from advanced state back to midpoint) matches uninterrupted baseline byte-for-byte.
    inplace = _build_session(payload, seed=2121, engagement_detection_range_m=5000.0)
    inplace.engine.battle_manager.detect_engagement(
        inplace.context.units_by_side,
        engagement_range_m=5000.0,
        timestamp=inplace.context.clock.current_time,
    )
    for _ in range(12):
        inplace.step()
    inplace.engine.set_state(copy.deepcopy(midpoint))
    for _ in range(10):
        inplace.step()
    assert inplace.engine.get_state() == baseline_final

    # 3. Atomic fail-closed rejection across all 5 split-brain tamper classes (both fresh AND in-place!).
    def _assert_atomic_reject(tampered_state: dict[str, Any], match: str) -> None:
        fresh_target = _build_session(payload, seed=2121, engagement_detection_range_m=5000.0)
        fresh_before = copy.deepcopy(fresh_target.engine.get_state())
        with pytest.raises(ValueError, match=match):
            fresh_target.engine.set_state(copy.deepcopy(tampered_state))
        assert fresh_target.engine.get_state() == fresh_before

        inplace_before = copy.deepcopy(inplace.engine.get_state())
        with pytest.raises(ValueError, match=match):
            inplace.engine.set_state(copy.deepcopy(tampered_state))
        assert inplace.engine.get_state() == inplace_before

    # Tamper 1: live fuel_remaining disagrees with StockpileManager Class III.
    t1 = copy.deepcopy(midpoint)
    t1["context"]["units_by_side"]["blue"][0]["fuel_remaining"] = 0.99
    _assert_atomic_reject(t1, "fuel_remaining")

    # Tamper 2: live weapon magazine M829 disagrees with StockpileManager Class V.
    t2 = copy.deepcopy(midpoint)
    w_states = t2["context"]["unit_weapon_states"][BLUE_UNIT]
    m256_state = next(ws for ws in w_states if ws["weapon_id"] == "m256_120mm")
    m256_state["ammo_state"]["rounds_by_type"][M829] = 9
    _assert_atomic_reject(t2, "disagrees with StockpileManager Class V")

    # Tamper 3: undeclared physical ammo > 0 on live weapon magazine.
    t3 = copy.deepcopy(midpoint)
    m256_t3 = next(
        ws for ws in t3["context"]["unit_weapon_states"][BLUE_UNIT] if ws["weapon_id"] == "m256_120mm"
    )
    m256_t3["ammo_state"]["rounds_by_type"]["m830a1_heat_mp"] = 5
    _assert_atomic_reject(t3, "undeclared physical ammunition")

    # Tamper 4: fractional Class V in StockpileManager unit inventory AND depot inventory.
    t4_unit = copy.deepcopy(midpoint)
    t4_unit["context"]["logistics_runtime"]["stockpile"]["unit_inventories"][BLUE_UNIT]["items"][
        str(CLASS_V)
    ][M829] = 1.5
    _assert_atomic_reject(t4_unit, "whole integer")

    t4_depot = copy.deepcopy(midpoint)
    t4_depot["context"]["logistics_runtime"]["stockpile"]["depots"]["blue_depot"]["inventory"]["items"][
        str(CLASS_V)
    ][M829] = 19.5
    _assert_atomic_reject(t4_depot, "whole integer")

    # Tamper 5: archived aggregate constituent snapshot has split-brain fuel or Class V.
    agg_payload = copy.deepcopy(payload)
    for side_cfg in agg_payload["sides"]:
        side_cfg["commander_profile"] = ""
        side_cfg["doctrine_template"] = ""
    agg_session = _build_session(agg_payload, seed=2121, engagement_detection_range_m=1.0)
    agg_session.context.aggregation_engine = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=agg_session.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=agg_session.context.event_bus,
    )
    agg_ids = [u.entity_id for u in agg_session.context.units_by_side["blue"]]
    agg_unit = agg_session.context.aggregation_engine.aggregate(
        agg_ids,
        agg_session.context,
    )
    assert agg_unit is not None
    agg_id = agg_unit.aggregate_id
    agg_checkpoint = copy.deepcopy(agg_session.engine.get_state())

    t5_fuel = copy.deepcopy(agg_checkpoint)
    t5_fuel["context"]["aggregation_engine"]["aggregates"][agg_id][
        "snapshots"
    ][0]["unit_state"]["fuel_remaining"] = 0.99
    agg_fresh = _build_session(agg_payload, seed=2121, engagement_detection_range_m=1.0)
    agg_fresh.context.aggregation_engine = AggregationEngine(
        config=AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2),
        rng=agg_fresh.context.rng_manager.get_stream(ModuleId.CORE),
        event_bus=agg_fresh.context.event_bus,
    )
    agg_before = copy.deepcopy(agg_fresh.engine.get_state())
    with pytest.raises(ValueError, match="fuel_remaining"):
        agg_fresh.engine.set_state(t5_fuel)
    assert agg_fresh.engine.get_state() == agg_before

    t5_ammo = copy.deepcopy(agg_checkpoint)
    snap0_weapons = t5_ammo["context"]["aggregation_engine"]["aggregates"][agg_id][
        "snapshots"
    ][0]["weapon_states"]
    next(ws for ws in snap0_weapons if ws["weapon_id"] == "m256_120mm")["ammo_state"][
        "rounds_by_type"
    ][M829] = 9
    with pytest.raises(ValueError, match="Class V"):
        agg_fresh.engine.set_state(t5_ammo)
    assert agg_fresh.engine.get_state() == agg_before
