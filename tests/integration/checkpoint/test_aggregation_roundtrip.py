"""REM-016 production-path aggregation, attachment, and checkpoint proofs.

Every test runs through the production ``SimulationRuntimeFactory`` ->
``PreparedScenario.build`` -> ``RuntimeSession`` -> ``SimulationEngine``
pipeline with strict catalog/loadout/morale/targeting/logistics validation.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from stochastic_warfare.c2.orders.air_orders import AircraftAvailability
from stochastic_warfare.c2.roe import RoeLevel
from stochastic_warfare.core.types import ModuleId
from stochastic_warfare.entities.base import Unit
from stochastic_warfare.entities.unit_classes.aerial import (
    AerialUnit,
    AirPosture,
    FlightState,
)
from stochastic_warfare.entities.unit_classes.air_defense import (
    AirDefenseUnit,
    RadarState,
)
from stochastic_warfare.entities.unit_classes.ground import GroundUnit, Posture
from stochastic_warfare.entities.unit_classes.naval import (
    NavalPosture,
    NavalUnit,
)
from stochastic_warfare.entities.unit_classes.support import SupportUnit
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.simulation.aggregation import (
    AggregationConfig,
    AggregationEngine,
)
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)


DATA_DIR = Path(__file__).resolve().parents[3] / "data"
BASE_SCENARIO = DATA_DIR / "scenarios" / "test_scenario" / "scenario.yaml"
LOGISTICS_SCENARIO = (
    DATA_DIR / "scenarios" / "test_campaign_logistics" / "scenario.yaml"
)


def _prepare_scenario(
    *,
    name: str,
    sides: list[dict[str, Any]],
    width_m: float = 100_000.0,
    height_m: float = 20_000.0,
    strategic_s: float = 3600.0,
    operational_s: float = 300.0,
    tactical_s: float = 5.0,
    duration_hours: float = 24.0,
    variant_id: str = "rem016",
) -> PreparedScenario:
    base = yaml.safe_load(BASE_SCENARIO.read_text(encoding="utf-8"))
    terrain = dict(base["terrain"])
    terrain["width_m"] = width_m
    terrain["height_m"] = height_m
    config = CampaignScenarioConfig.model_validate({
        "name": name,
        "date": base["date"],
        "duration_hours": duration_hours,
        "tick_resolution": {
            "strategic_s": strategic_s,
            "operational_s": operational_s,
            "tactical_s": tactical_s,
        },
        "terrain": terrain,
        "sides": sides,
        "objectives": [
            {
                "objective_id": "obj_center",
                "position": [width_m * 0.5, height_m * 0.5],
                "radius_m": 500.0,
                "type": "territory",
            },
        ],
        "victory_conditions": [
            {"type": "time_expired"},
        ],
    })
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        [AnalysisVariant(variant_id=variant_id)],
    )


def _build_session(
    prepared: PreparedScenario,
    *,
    variant_id: str = "rem016",
    seed: int = 1601,
    max_ticks: int = 100,
    agg_config: AggregationConfig | None = None,
    enable_strategic_movement: bool = True,
    engagement_detection_range_m: float | None = None,
) -> RuntimeSession:
    campaign_kwargs: dict[str, Any] = {
        "enable_strategic_movement": enable_strategic_movement,
    }
    if engagement_detection_range_m is not None:
        campaign_kwargs["engagement_detection_range_m"] = engagement_detection_range_m
    session = prepared.build(
        variant_id,
        seed=seed,
        max_ticks=max_ticks,
        strict_mode=True,
        campaign_config=CampaignConfig(**campaign_kwargs),
    )
    if agg_config is not None:
        ctx = session.context
        ctx.aggregation_engine = AggregationEngine(
            config=agg_config,
            rng=ctx.rng_manager.get_stream(ModuleId.CORE),
            event_bus=ctx.event_bus,
        )
    return session


def _prepare_logistics_scenario(*, variant_id: str = "rem016-log") -> PreparedScenario:
    payload = load_campaign_scenario_config(
        LOGISTICS_SCENARIO,
    ).model_dump(mode="python")
    payload["name"] = "REM-016 Production Logistics Aggregation"
    payload["duration_hours"] = 48.0
    payload["victory_conditions"] = [{"type": "time_expired"}]
    payload["reinforcements"] = []
    # Strip commander/doctrine profiles so no uncoordinated commander/school owners
    # are active while keeping full production LogisticsRuntime, depots, and routes.
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
    payload["sides"][0]["units"] = [
        {"unit_type": "m1a2", "count": 2, "position": [2000.0, 7500.0]},
    ]
    payload["sides"][1]["units"] = [
        {"unit_type": "m1a2", "count": 2, "position": [28000.0, 7500.0]},
    ]
    config = CampaignScenarioConfig.model_validate(payload)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        [AnalysisVariant(variant_id=variant_id)],
    )


def test_production_multiclass_aggregation_checkpoint_while_aggregated_and_after_disaggregation(
) -> None:
    """Live weapons/sensors/subclass fields survive aggregate+checkpoint and fire identically."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=50_000.0,
        disaggregate_distance_m=20_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_scenario(
        name="REM-016 Tactical Combat Continuation",
        width_m=24_000.0,
        height_m=10_000.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {"unit_type": "m1a2", "count": 2, "position": [4000.0, 5000.0]},
                ],
                "experience_level": 0.85,
            },
            {
                "side": "red",
                "units": [
                    {"unit_type": "t72m", "count": 2, "position": [7200.0, 5000.0]},
                ],
                "experience_level": 0.65,
            },
        ],
    )

    control = _build_session(
        prepared,
        seed=1601,
        agg_config=agg_cfg,
        engagement_detection_range_m=3000.0,
    )
    ctx = control.context
    blue_units = list(ctx.units_by_side["blue"])
    blue_ids = [u.entity_id for u in blue_units]
    assert len(blue_units) == 2
    assert all(type(u) is GroundUnit for u in blue_units)

    # Mutate concrete GroundUnit subclass fields, live weapon ammo/maintenance/cooldown,
    # and live equipment/sensor condition before aggregating.
    u0 = blue_units[0]
    assert isinstance(u0, GroundUnit)
    u0.posture = Posture.DUG_IN
    u0.dug_in_time = 240.0
    u0.fuel_remaining = 0.71

    u0_weapon_att = ctx.unit_weapons[u0.entity_id][0]
    first_ammo = next(iter(u0_weapon_att.weapon.ammo_state.rounds_by_type))
    assert u0_weapon_att.weapon.fire(first_ammo)
    assert u0_weapon_att.weapon.fire(first_ammo)
    u0_weapon_att.weapon.last_fire_time_s = 12.5
    u0_weapon_att.weapon.equipment.condition = 0.78

    u0_sensor_att = ctx.unit_sensor_attachments[u0.entity_id][0]
    u0_sensor_att.sensor.equipment.condition = 0.83

    expected_unit_states = {
        u.entity_id: copy.deepcopy(u.get_state()) for u in blue_units
    }
    expected_weapon_states = {
        uid: [att.weapon.get_state() for att in ctx.unit_weapons[uid]]
        for uid in blue_ids
    }
    expected_sensor_states = {
        uid: [att.sensor.get_state() for att in ctx.unit_sensor_attachments[uid]]
        for uid in blue_ids
    }
    rng_before = copy.deepcopy(ctx.rng_manager.get_state())

    # Aggregate Blue armor platoon and verify SimulationContext coherence + zero RNG use.
    agg = ctx.aggregation_engine.aggregate(blue_ids, ctx)
    assert agg is not None
    assert agg.aggregate_id == "agg_0000"
    assert [u.entity_id for u in ctx.units_by_side["blue"]] == ["agg_0000"]
    assert ctx.unit_weapons["agg_0000"] == ()
    assert ctx.unit_sensor_attachments["agg_0000"] == ()
    assert "agg_0000" in ctx.morale_states
    assert "agg_0000" in ctx.tactical_targeting.registered_unit_sides
    assert ctx.rng_manager.get_state() == rng_before

    # Byte checkpoint WHILE aggregated -> restore into fresh RuntimeSession.
    ckpt_while_agg = control.engine.checkpoint()
    resumed_from_agg = _build_session(
        prepared,
        seed=1601,
        agg_config=agg_cfg,
        engagement_detection_range_m=3000.0,
    )
    resumed_from_agg.engine.restore(ckpt_while_agg)
    assert resumed_from_agg.engine.checkpoint() == ckpt_while_agg
    assert set(resumed_from_agg.context.aggregation_engine.active_aggregates) == {
        "agg_0000",
    }

    # Disaggregate on both uninterrupted control and checkpoint-restored session.
    rng_before_disagg = copy.deepcopy(ctx.rng_manager.get_state())
    assert control.context.aggregation_engine.disaggregate(
        "agg_0000",
        control.context,
    ) == blue_ids
    assert resumed_from_agg.context.aggregation_engine.disaggregate(
        "agg_0000",
        resumed_from_agg.context,
    ) == blue_ids
    assert control.context.rng_manager.get_state() == rng_before_disagg

    for session in (control, resumed_from_agg):
        s_ctx = session.context
        assert [u.entity_id for u in s_ctx.units_by_side["blue"]] == blue_ids
        for unit in s_ctx.units_by_side["blue"]:
            uid = unit.entity_id
            assert type(unit) is GroundUnit
            assert unit.get_state() == expected_unit_states[uid]
            assert [
                att.weapon.get_state() for att in s_ctx.unit_weapons[uid]
            ] == expected_weapon_states[uid]
            assert [
                att.sensor.get_state()
                for att in s_ctx.unit_sensor_attachments[uid]
            ] == expected_sensor_states[uid]
            for att in s_ctx.unit_weapons[uid]:
                assert att.weapon.equipment is unit.equipment[att.source_equipment_index]
            for att in s_ctx.unit_sensor_attachments[uid]:
                assert att.sensor.equipment is unit.equipment[att.source_equipment_index]

    # Byte checkpoint AFTER disaggregation -> restore into BOTH:
    # (a) fresh unaggregated session, and (b) actively aggregated session.
    ckpt_after_disagg = control.engine.checkpoint()
    assert resumed_from_agg.engine.checkpoint() == ckpt_after_disagg

    resumed_post_fresh = _build_session(
        prepared,
        seed=1601,
        agg_config=agg_cfg,
        engagement_detection_range_m=3000.0,
    )
    resumed_post_fresh.engine.restore(ckpt_after_disagg)
    assert resumed_post_fresh.engine.checkpoint() == ckpt_after_disagg

    resumed_post_from_agg = _build_session(
        prepared,
        seed=1601,
        agg_config=agg_cfg,
        engagement_detection_range_m=3000.0,
    )
    resumed_post_from_agg.engine.restore(ckpt_while_agg)
    assert "agg_0000" in resumed_post_from_agg.context.aggregation_engine.active_aggregates
    resumed_post_from_agg.engine.restore(ckpt_after_disagg)
    assert resumed_post_from_agg.context.aggregation_engine.active_aggregates == {}
    assert resumed_post_from_agg.engine.checkpoint() == ckpt_after_disagg

    # Advance all 4 sessions through operational approach into tactical combat ticks.
    shots_before = sum(
        att.weapon.ammo_state.total_rounds_fired
        for uid in blue_ids
        for att in control.context.unit_weapons[uid]
    )
    for _ in range(40):
        done_control = control.step()
        assert resumed_from_agg.step() == done_control
        assert resumed_post_fresh.step() == done_control
        assert resumed_post_from_agg.step() == done_control
        shots_now = sum(
            att.weapon.ammo_state.total_rounds_fired
            for uid in blue_ids
            for att in control.context.unit_weapons[uid]
        )
        if done_control or shots_now > shots_before:
            break

    shots_after = sum(
        att.weapon.ammo_state.total_rounds_fired
        for uid in blue_ids
        for att in control.context.unit_weapons[uid]
    )
    assert shots_after > shots_before

    final_control = control.engine.checkpoint()
    assert resumed_from_agg.engine.checkpoint() == final_control
    assert resumed_post_fresh.engine.checkpoint() == final_control
    assert resumed_post_from_agg.engine.checkpoint() == final_control


def test_production_enabled_vs_disabled_aggregation_lifecycle_and_checkpoint() -> None:
    """Enabled engine auto-aggregates/syncs/auto-disaggregates; disabled control never aggregates."""
    prepared = _prepare_scenario(
        name="REM-016 Enabled vs Disabled Lifecycle",
        width_m=100_000.0,
        height_m=10_000.0,
        strategic_s=1800.0,
        operational_s=300.0,
        tactical_s=5.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {"unit_type": "m1a2", "count": 2, "position": [5000.0, 5000.0]},
                ],
            },
            {
                "side": "red",
                "units": [
                    {"unit_type": "t72m", "count": 2, "position": [95000.0, 5000.0]},
                ],
            },
        ],
    )
    enabled_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=50_000.0,
        disaggregate_distance_m=30_000.0,
        min_units_to_aggregate=2,
    )
    disabled_cfg = AggregationConfig(enable_aggregation=False)

    enabled = _build_session(prepared, seed=1602, agg_config=enabled_cfg)
    disabled = _build_session(prepared, seed=1602, agg_config=disabled_cfg)

    # First strategic tick: forces are ~90 km apart with no active battle -> enabled
    # auto-aggregates both distant forces; disabled control keeps individual units.
    assert not enabled.step()
    assert not disabled.step()
    assert disabled.context.aggregation_engine.active_aggregates == {}
    assert len(disabled.context.units_by_side["blue"]) == 2
    assert len(disabled.context.units_by_side["red"]) == 2

    active_aggs = enabled.context.aggregation_engine.active_aggregates
    assert len(active_aggs) == 2
    for agg_id, agg in active_aggs.items():
        proxy = next(
            u for u in enabled.context.all_units() if u.entity_id == agg_id
        )
        assert agg.position == proxy.position

    # Advance one more strategic tick so proxies move, then checkpoint WHILE aggregated.
    assert not enabled.step()
    ckpt_moving = enabled.engine.checkpoint()

    resumed = _build_session(prepared, seed=1602, agg_config=enabled_cfg)
    resumed.engine.restore(ckpt_moving)
    assert resumed.engine.checkpoint() == ckpt_moving

    # Advance both while proxies remain outside engagement range, verifying
    # synced proxy positions and bit-for-bit checkpoint equality across movement.
    for _ in range(2):
        d1 = enabled.step()
        d2 = resumed.step()
        assert d1 == d2
        assert resumed.engine.checkpoint() == enabled.engine.checkpoint()
        if d1:
            break

    # Explicitly verify disaggregation trigger when an approaching battle
    # comes within disaggregate_distance_m of an active proxy.
    remaining_aggs = enabled.context.aggregation_engine.active_aggregates
    assert len(remaining_aggs) == 2
    agg_id, agg = next(iter(sorted(remaining_aggs.items())))
    triggered = enabled.context.aggregation_engine.check_disaggregation_triggers(
        enabled.context,
        battle_positions=[agg.position],
    )
    assert agg_id in triggered
    enabled.context.aggregation_engine.disaggregate(agg_id, enabled.context)
    resumed.context.aggregation_engine.disaggregate(agg_id, resumed.context)
    assert resumed.engine.checkpoint() == enabled.engine.checkpoint()


@pytest.mark.parametrize(
    ("unit_type", "expected_cls", "pos_z"),
    (
        ("m1a2", GroundUnit, 0.0),
        ("patriot", AirDefenseUnit, 0.0),
        ("hemtt", SupportUnit, 0.0),
        ("ddg51", NavalUnit, 0.0),
        ("a10a", AerialUnit, 1500.0),
    ),
)
def test_production_all_five_catalog_subclasses_checkpoint_roundtrip(
    unit_type: str,
    expected_cls: type[Unit],
    pos_z: float,
) -> None:
    """All 5 catalog concrete subclasses round-trip through production factory + byte checkpoint."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=50_000.0,
        disaggregate_distance_m=20_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_scenario(
        name=f"REM-016 Subclass {unit_type}",
        width_m=100_000.0,
        height_m=20_000.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": unit_type,
                        "count": 2,
                        "position": [10000.0, 10000.0, pos_z],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {"unit_type": "m1a2", "count": 1, "position": [90000.0, 10000.0]},
                ],
            },
        ],
    )
    control = _build_session(
        prepared,
        seed=1603,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    ctx = control.context
    blue_units = list(ctx.units_by_side["blue"])
    blue_ids = [u.entity_id for u in blue_units]
    assert len(blue_units) == 2
    assert all(type(u) is expected_cls for u in blue_units)

    # Apply distinct subclass-specific mutation to the first unit.
    u0 = blue_units[0]
    if isinstance(u0, GroundUnit):
        u0.posture = Posture.DEFENSIVE
        u0.dug_in_time = 95.0
        u0.fuel_remaining = 0.64
    elif isinstance(u0, AirDefenseUnit):
        u0.radar_state = RadarState.EMCON
        u0.ready_missiles = max(0, u0.ready_missiles - 1)
    elif isinstance(u0, SupportUnit):
        u0.cargo_current_tons = min(u0.cargo_capacity_tons, 4.5)
    elif isinstance(u0, NavalUnit):
        u0.hull_integrity = 0.83
        u0.naval_posture = NavalPosture.BATTLE_STATIONS
        u0.fuel_remaining = 0.72
    elif isinstance(u0, AerialUnit):
        u0.flight_state = FlightState.AIRBORNE
        u0.air_posture = AirPosture.ON_STATION
        u0.fuel_remaining = 0.58
        u0.loiter_time_remaining = 900.0

    # Mutate first weapon and sensor attachment if the catalog unit carries them.
    if ctx.unit_weapons[u0.entity_id]:
        w0 = ctx.unit_weapons[u0.entity_id][0].weapon
        ammo_id = next(iter(w0.ammo_state.rounds_by_type))
        if w0.ammo_state.rounds_by_type[ammo_id] > 0:
            assert w0.fire(ammo_id)
        w0.last_fire_time_s = 33.0
        w0.equipment.condition = 0.79
    if ctx.unit_sensor_attachments[u0.entity_id]:
        ctx.unit_sensor_attachments[u0.entity_id][0].sensor.equipment.condition = 0.81

    expected_unit_states = {u.entity_id: copy.deepcopy(u.get_state()) for u in blue_units}
    expected_weapon_states = {
        uid: [att.weapon.get_state() for att in ctx.unit_weapons[uid]]
        for uid in blue_ids
    }
    expected_sensor_states = {
        uid: [att.sensor.get_state() for att in ctx.unit_sensor_attachments[uid]]
        for uid in blue_ids
    }

    agg = ctx.aggregation_engine.aggregate(blue_ids, ctx)
    assert agg is not None
    ckpt = control.engine.checkpoint()

    resumed = _build_session(
        prepared,
        seed=1603,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    resumed.engine.restore(ckpt)
    assert resumed.engine.checkpoint() == ckpt

    assert control.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        control.context,
    ) == blue_ids
    assert resumed.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        resumed.context,
    ) == blue_ids

    for unit in resumed.context.units_by_side["blue"]:
        uid = unit.entity_id
        assert type(unit) is expected_cls
        assert unit.get_state() == expected_unit_states[uid]
        assert [
            att.weapon.get_state() for att in resumed.context.unit_weapons[uid]
        ] == expected_weapon_states[uid]
        assert [
            att.sensor.get_state()
            for att in resumed.context.unit_sensor_attachments[uid]
        ] == expected_sensor_states[uid]
        for att in resumed.context.unit_weapons[uid]:
            assert att.weapon.equipment is unit.equipment[att.source_equipment_index]
        for att in resumed.context.unit_sensor_attachments[uid]:
            assert att.sensor.equipment is unit.equipment[att.source_equipment_index]

    assert resumed.engine.checkpoint() == control.engine.checkpoint()
    if unit_type != "a10a":
        # Non-aerial units stay clear of ATO auto-registration and continue identically.
        assert control.step() == resumed.step()
        assert resumed.engine.checkpoint() == control.engine.checkpoint()


def test_production_logistics_runtime_aggregation_checkpoint_continuation() -> None:
    """Enabled LogisticsRuntime depots, unit profiles, routes, and cadence round-trip cleanly."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=100_000.0,
        disaggregate_distance_m=5_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_logistics_scenario()
    control = _build_session(
        prepared,
        variant_id="rem016-log",
        seed=1604,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    ctx = control.context
    assert ctx.logistics_runtime is not None and ctx.logistics_runtime.enabled
    blue_ids = [u.entity_id for u in ctx.units_by_side["blue"]]
    assert len(blue_ids) == 2

    # Advance 1 strategic tick (3600s) so LogisticsRuntime runs an initial quantum.
    assert not control.step()
    depot_water_before = ctx.stockpile_manager.get_depot("blue_main_depot").inventory.get_state()[
        "items"
    ][str(int(SupplyClass.CLASS_I))]["water_potable"]

    agg = ctx.aggregation_engine.aggregate(blue_ids, ctx)
    assert agg is not None
    assert agg.aggregate_id in ctx.stockpile_manager.registered_unit_ids()
    assert all(
        uid not in ctx.stockpile_manager.registered_unit_ids()
        for uid in blue_ids
    )

    # Run 1 tick while aggregated so LogisticsRuntime updates the active proxy.
    assert not control.step()
    ckpt_while_agg = control.engine.checkpoint()

    resumed = _build_session(
        prepared,
        variant_id="rem016-log",
        seed=1604,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    resumed.engine.restore(ckpt_while_agg)
    assert resumed.engine.checkpoint() == ckpt_while_agg

    # Disaggregate both sessions and run 2 more logistics quanta.
    assert control.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        control.context,
    ) == blue_ids
    assert resumed.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        resumed.context,
    ) == blue_ids
    assert set(blue_ids) <= set(resumed.context.stockpile_manager.registered_unit_ids())
    assert agg.aggregate_id not in resumed.context.stockpile_manager.registered_unit_ids()

    for _ in range(2):
        assert control.step() == resumed.step()

    depot_water_after = control.context.stockpile_manager.get_depot(
        "blue_main_depot",
    ).inventory.get_state()["items"][str(int(SupplyClass.CLASS_I))]["water_potable"]
    assert depot_water_after <= depot_water_before
    assert resumed.engine.checkpoint() == control.engine.checkpoint()


def test_production_attrition_while_aggregated_checkpoint_continuation() -> None:
    """Proportional combat attrition persists through checkpoint and continues identically."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=100_000.0,
        disaggregate_distance_m=5_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_logistics_scenario(variant_id="rem016-attr")
    control = _build_session(
        prepared,
        variant_id="rem016-attr",
        seed=1605,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    ctx = control.context
    blue_ids = [u.entity_id for u in ctx.units_by_side["blue"]]
    initial_crew = sum(
        sum(1 for m in u.personnel if m.is_effective())
        for u in ctx.units_by_side["blue"]
    )
    initial_water = ctx.stockpile_manager.get_unit_inventory(
        blue_ids[0],
    ).get_state()["items"][str(int(SupplyClass.CLASS_I))]["water_potable"]
    initial_ammo = sum(
        ctx.unit_weapons[blue_ids[0]][0].weapon.ammo_state.rounds_by_type.values(),
    )

    agg = ctx.aggregation_engine.aggregate(blue_ids, ctx)
    assert agg is not None
    updated = ctx.aggregation_engine.apply_aggregate_losses(
        agg.aggregate_id,
        ctx,
        personnel_loss_fraction=0.5,
        equipment_degradation_fraction=0.25,
        ammo_expenditure_fraction=0.25,
        supply_loss_fraction=0.3,
    )
    assert updated.aggregate_personnel == initial_crew - int(round(initial_crew * 0.5))

    ckpt = control.engine.checkpoint()
    resumed = _build_session(
        prepared,
        variant_id="rem016-attr",
        seed=1605,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    resumed.engine.restore(ckpt)
    assert resumed.engine.checkpoint() == ckpt

    assert control.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        control.context,
    ) == blue_ids
    assert resumed.context.aggregation_engine.disaggregate(
        agg.aggregate_id,
        resumed.context,
    ) == blue_ids

    r_blue = resumed.context.units_by_side["blue"]
    assert all(type(u) is GroundUnit for u in r_blue)
    assert sum(
        sum(1 for m in u.personnel if m.is_effective()) for u in r_blue
    ) == updated.aggregate_personnel
    assert r_blue[0].equipment[0].condition == pytest.approx(0.75)
    assert sum(
        resumed.context.unit_weapons[blue_ids[0]][0].weapon.ammo_state.rounds_by_type.values(),
    ) < initial_ammo
    assert resumed.context.stockpile_manager.get_unit_inventory(
        blue_ids[0],
    ).get_state()["items"][str(int(SupplyClass.CLASS_I))]["water_potable"] == pytest.approx(
        initial_water * 0.7,
    )

    assert control.step() == resumed.step()
    assert resumed.engine.checkpoint() == control.engine.checkpoint()


@pytest.mark.parametrize(
    ("mutation", "error_match"),
    (
        ("unknown_unit_class", "Unknown aggregation unit_class"),
        ("bad_subclass_field", "dug_in_time"),
        ("bad_weapon_ammo_topology", "ammunition topology"),
        ("weapon_condition_mismatch", "equipment condition disagrees"),
        ("sensor_condition_mismatch", "equipment condition disagrees"),
        ("nonfinite_attrition", "finite"),
        ("duplicate_constituent_id", "Duplicate.*blue_m1a2_0000"),
        ("side_mismatch", "side disagrees"),
        ("proxy_nonempty_weapons", "empty runtime loadout"),
        ("populated_ato_owner", "ato_engine"),
        ("populated_roe_owner", "roe_engine"),
    ),
)
def test_production_checkpoint_rejects_corrupted_aggregates_atomically(
    mutation: str,
    error_match: str,
) -> None:
    """Every malformed aggregate checkpoint fails closed before mutating live production state."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=50_000.0,
        disaggregate_distance_m=20_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_scenario(
        name="REM-016 Atomic Checkpoint Corruption",
        width_m=60_000.0,
        height_m=10_000.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {"unit_type": "m1a2", "count": 2, "position": [2000.0, 5000.0]},
                ],
            },
            {
                "side": "red",
                "units": [
                    {"unit_type": "t72m", "count": 1, "position": [58000.0, 5000.0]},
                ],
            },
        ],
    )
    source = _build_session(
        prepared,
        seed=1606,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    blue_ids = [u.entity_id for u in source.context.units_by_side["blue"]]
    agg = source.context.aggregation_engine.aggregate(blue_ids, source.context)
    assert agg is not None
    valid_state = copy.deepcopy(source.engine.get_state())
    corrupted = copy.deepcopy(valid_state)
    ctx_state = corrupted["context"]
    agg_entry = ctx_state["aggregation_engine"]["aggregates"][agg.aggregate_id]
    snap0 = agg_entry["snapshots"][0]

    if mutation == "unknown_unit_class":
        snap0["unit_state"]["unit_class"] = "ForgedGroundUnit"
    elif mutation == "bad_subclass_field":
        snap0["unit_state"]["dug_in_time"] = -5.0
    elif mutation == "bad_weapon_ammo_topology":
        snap0["weapon_states"][0]["ammo_state"]["rounds_by_type"]["forged_ammo"] = 1
    elif mutation == "weapon_condition_mismatch":
        snap0["weapon_states"][0]["equipment_condition"] = 0.12
    elif mutation == "sensor_condition_mismatch":
        snap0["sensor_states"][0]["equipment_condition"] = 0.12
    elif mutation == "nonfinite_attrition":
        agg_entry["attrition"]["personnel_loss_fraction"] = float("nan")
    elif mutation == "duplicate_constituent_id":
        agg_entry["snapshots"][1]["unit_state"]["entity_id"] = (
            snap0["unit_state"]["entity_id"]
        )
    elif mutation == "side_mismatch":
        snap0["original_side"] = "red"
    elif mutation == "proxy_nonempty_weapons":
        ctx_state["unit_weapon_states"][agg.aggregate_id] = [{}]
    elif mutation == "populated_ato_owner":
        source.context.ato_engine.register_aircraft(
            AircraftAvailability(unit_id="forged_air"),
        )
        ctx_state["ato_engine"] = copy.deepcopy(source.context.ato_engine.get_state())
    elif mutation == "populated_roe_owner":
        source.context.roe_engine.set_unit_roe(blue_ids[0], RoeLevel.WEAPONS_HOLD)
        ctx_state["roe_engine"] = copy.deepcopy(source.context.roe_engine.get_state())

    # Verify both a fresh unaggregated session and an actively aggregated session stay untouched.
    fresh_target = _build_session(
        prepared,
        seed=1606,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    agg_target = _build_session(
        prepared,
        seed=1606,
        agg_config=agg_cfg,
        enable_strategic_movement=False,
    )
    agg_target.engine.set_state(valid_state)

    for target in (fresh_target, agg_target):
        before_bytes = target.engine.checkpoint()
        with pytest.raises(ValueError, match=error_match):
            target.engine.set_state(corrupted)
        assert target.engine.checkpoint() == before_bytes
