"""Unit tests for AggregationEngine — force aggregation/disaggregation.

Phase 75d: Edge cases NOT covered by test_phase_13a7_aggregation.py.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stochastic_warfare.c2.orders.air_orders import (
    AircraftAvailability,
    ATOPlanningEngine,
)
from stochastic_warfare.c2.roe import RoeEngine, RoeLevel
from stochastic_warfare.combat.ammunition import AmmoLoader, WeaponLoader
from stochastic_warfare.core.era import Era, get_era_config
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.detection.sensors import SensorLoader
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory, EquipmentItem
from stochastic_warfare.entities.loader import UnitLoader
from stochastic_warfare.entities.personnel import (
    CrewMember,
    CrewRole,
    InjuryState,
    SkillLevel,
)
from stochastic_warfare.entities.unit_classes.aerial import (
    AerialUnit,
    AerialUnitType,
    AirPosture,
    FlightState,
)
from stochastic_warfare.entities.unit_classes.air_defense import (
    ADUnitType,
    AirDefenseUnit,
    RadarState,
)
from stochastic_warfare.entities.unit_classes.ground import (
    GroundUnit,
    GroundUnitType,
    Posture,
)
from stochastic_warfare.entities.unit_classes.naval import (
    NavalPosture,
    NavalUnit,
    NavalUnitType,
)
from stochastic_warfare.entities.unit_classes.support import (
    SupportUnit,
    SupportUnitType,
)
from stochastic_warfare.logistics.stockpile import StockpileManager
from stochastic_warfare.logistics.supply_classes import (
    SupplyClass,
    SupplyInventory,
)
from stochastic_warfare.morale.runtime import MoraleRegistration, MoraleRuntime
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.aggregation import (
    ALLOWED_AGGREGATION_UNIT_CLASSES,
    AggregationAttrition,
    AggregationConfig,
    AggregationEngine,
)
from stochastic_warfare.simulation.equipment_mappings import (
    EQUIPMENT_MAPPING_REGISTRY,
)
from stochastic_warfare.simulation.loadouts import RuntimeLoadoutBuilder
from stochastic_warfare.simulation.tactical_targeting import (
    TacticalTargetingRuntime,
)

from .conftest import _rng

_DATA_DIR = Path(__file__).resolve().parents[3] / "data"


# ===================================================================
# Config
# ===================================================================


class TestAggregationConfig:
    """AggregationConfig defaults and validation."""

    def test_default_disabled(self):
        cfg = AggregationConfig()
        assert cfg.enable_aggregation is False

    def test_distance_defaults(self):
        cfg = AggregationConfig()
        assert cfg.aggregation_distance_m == 50_000.0
        assert cfg.disaggregate_distance_m == 20_000.0

    def test_min_units(self):
        cfg = AggregationConfig()
        assert cfg.min_units_to_aggregate == 4


# ===================================================================
# Engine — aggregate method
# ===================================================================


def _make_real_unit(
    unit_id: str,
    side: str,
    position: Position,
    personnel_count: int = 10,
) -> Unit:
    """Create a real Unit with checkpointable personnel state."""
    return Unit(
        entity_id=unit_id,
        side=side,
        position=position,
        personnel=[
            CrewMember(
                member_id=f"{unit_id}-p{i}",
                role=CrewRole.RIFLEMAN,
                skill=SkillLevel.TRAINED,
                experience=0.5,
            )
            for i in range(personnel_count)
        ],
        unit_type="infantry",
        speed=5.0,
        max_speed=10.0,
        name=f"Unit {unit_id}",
    )


def _make_agg_ctx(
    units_by_side: dict[str, list[Unit]],
    initial_morale: dict[str, MoraleState] | None = None,
) -> SimpleNamespace:
    """Create an aggregation context with exact runtime-owned morale."""
    units = [unit for side_units in units_by_side.values() for unit in side_units]
    units_by_id = {unit.entity_id: unit for unit in units}
    if len(units_by_id) != len(units):
        raise ValueError("Aggregation test roster contains duplicate unit IDs")
    states = initial_morale or {}
    runtime = MoraleRuntime(EventBus(), _rng())
    runtime.register_units(
        tuple(
            MoraleRegistration(
                unit_id,
                states.get(unit_id, MoraleState.STEADY),
            )
            for unit_id in sorted(units_by_id)
        ),
        units_by_id,
    )
    ctx = SimpleNamespace(
        units_by_side=units_by_side,
        morale_runtime=runtime,
        morale_states=runtime.states,
        unit_weapons={unit_id: () for unit_id in units_by_id},
        unit_sensor_attachments={unit_id: () for unit_id in units_by_id},
        unit_sensors={unit_id: () for unit_id in units_by_id},
        equipment_resolutions={unit_id: () for unit_id in units_by_id},
        tactical_targeting=TacticalTargetingRuntime(
            sensing_aware_standoff_enabled=True,
            unit_sides={
                unit_id: (
                    unit.side
                    if isinstance(unit.side, str)
                    else unit.side.value
                )
                for unit_id, unit in units_by_id.items()
            },
        ),
        stockpile_manager=None,
    )
    return ctx


class TestAggregationEngine:
    """Aggregation engine operations."""

    def test_snapshot_captures_state(self):
        engine = AggregationEngine(rng=_rng(), event_bus=EventBus())
        u = _make_real_unit("u1", "blue", Position(100.0, 200.0, 0.0))
        ctx = _make_agg_ctx({"blue": [u]})
        snapshot = engine.snapshot_unit(u, ctx)
        assert snapshot.original_side == "blue"
        assert not hasattr(snapshot, "morale_state")

    def test_too_few_returns_none(self):
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=10)
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        units = [
            _make_real_unit(f"u{i}", "blue", Position(float(i * 10), 0.0, 0.0))
            for i in range(3)
        ]
        ctx = _make_agg_ctx({"blue": units})
        result = engine.aggregate(["u0", "u1", "u2"], ctx)
        assert result is None

    def test_id_increments(self):
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        units = [
            _make_real_unit(f"u{i}", "blue", Position(float(i), 0, 0))
            for i in range(4)
        ]
        ctx = _make_agg_ctx({"blue": units})
        r1 = engine.aggregate(["u0", "u1"], ctx)
        assert r1 is not None
        engine.disaggregate(r1.aggregate_id, ctx)
        r2 = engine.aggregate(["u2", "u3"], ctx)
        assert r2 is not None
        assert r1.aggregate_id != r2.aggregate_id

    def test_second_same_side_aggregate_is_explicitly_unsupported(self):
        cfg = AggregationConfig(
            enable_aggregation=True,
            min_units_to_aggregate=2,
        )
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        units = [
            _make_real_unit(f"u{i}", "blue", Position(float(i), 0, 0))
            for i in range(4)
        ]
        ctx = _make_agg_ctx({"blue": units})
        first = engine.aggregate(["u0", "u1"], ctx)
        assert first is not None
        before = engine.get_state()

        with pytest.raises(ValueError, match="already has active aggregate"):
            engine.aggregate(["u2", "u3"], ctx)

        assert engine.get_state() == before


# ===================================================================
# Aggregate state
# ===================================================================


class TestAggregationState:
    """Aggregate unit properties."""

    def test_centroid_position(self):
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        u1 = _make_real_unit("u1", "blue", Position(0.0, 0.0, 0.0))
        u2 = _make_real_unit("u2", "blue", Position(100.0, 0.0, 0.0))
        ctx = _make_agg_ctx({"blue": [u1, u2]})
        agg = engine.aggregate(["u1", "u2"], ctx)
        assert agg is not None
        assert agg.position.easting == pytest.approx(50.0)

    def test_aggregate_state_does_not_duplicate_morale(self):
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        u1 = _make_real_unit("u1", "blue", Position(0, 0, 0))
        u2 = _make_real_unit("u2", "blue", Position(10, 0, 0))
        ctx = _make_agg_ctx(
            {"blue": [u1, u2]},
            {"u1": MoraleState.STEADY, "u2": MoraleState.BROKEN},
        )
        agg = engine.aggregate(["u1", "u2"], ctx)
        assert agg is not None
        assert ctx.morale_runtime.states == {
            agg.aggregate_id: MoraleState.BROKEN,
        }
        assert not hasattr(agg, "morale_state")
        assert "morale_state" not in engine.get_state()["aggregates"][
            agg.aggregate_id
        ]

    def test_combat_power_sum(self):
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(), event_bus=EventBus())
        u1 = _make_real_unit("u1", "blue", Position(0, 0, 0), personnel_count=10)
        u2 = _make_real_unit("u2", "blue", Position(10, 0, 0), personnel_count=20)
        ctx = _make_agg_ctx({"blue": [u1, u2]})
        agg = engine.aggregate(["u1", "u2"], ctx)
        assert agg is not None
        assert agg.aggregate_personnel == 30


# ===================================================================
# REM-016: Subclass, weapon, sensor, supply, attrition & fail-closed
# ===================================================================


def _real_loadout_builder(
    reachable_unit_types: tuple[str, ...] = ("m1a2", "patriot"),
) -> tuple[UnitLoader, RuntimeLoadoutBuilder]:
    unit_loader = UnitLoader(_DATA_DIR / "units")
    unit_loader.load_all()
    weapon_loader = WeaponLoader(_DATA_DIR / "weapons")
    weapon_loader.load_all()
    ammo_loader = AmmoLoader(_DATA_DIR / "ammunition")
    ammo_loader.load_all()
    sensor_loader = SensorLoader(_DATA_DIR / "sensors")
    sensor_loader.load_all()
    builder = RuntimeLoadoutBuilder(
        weapon_loader=weapon_loader,
        ammo_loader=ammo_loader,
        sensor_loader=sensor_loader,
        unit_definitions=unit_loader.definitions(),
        era_config=get_era_config(Era.MODERN),
        assignment_overrides={},
        reachable_unit_types=reachable_unit_types,
        registry=EQUIPMENT_MAPPING_REGISTRY,
    )
    return unit_loader, builder


def _make_equipped_ctx(
    units_by_side: dict[str, list[Unit]],
    *,
    loadout_builder: RuntimeLoadoutBuilder | None = None,
    stockpile_manager: StockpileManager | None = None,
    initial_morale: dict[str, MoraleState] | None = None,
) -> SimpleNamespace:
    units = [unit for side_units in units_by_side.values() for unit in side_units]
    units_by_id = {unit.entity_id: unit for unit in units}
    states = initial_morale or {}
    runtime = MoraleRuntime(EventBus(), _rng())
    runtime.register_units(
        tuple(
            MoraleRegistration(
                unit_id,
                states.get(unit_id, MoraleState.STEADY),
            )
            for unit_id in sorted(units_by_id)
        ),
        units_by_id,
    )
    if loadout_builder is not None:
        built = loadout_builder.build(units)
        unit_weapons = dict(built.unit_weapons)
        unit_sensor_attachments = dict(built.unit_sensor_attachments)
        unit_sensors = dict(built.unit_sensors)
        equipment_resolutions = dict(built.equipment_resolutions)
    else:
        unit_weapons = {uid: () for uid in units_by_id}
        unit_sensor_attachments = {uid: () for uid in units_by_id}
        unit_sensors = {uid: () for uid in units_by_id}
        equipment_resolutions = {uid: () for uid in units_by_id}
    return SimpleNamespace(
        units_by_side=units_by_side,
        morale_runtime=runtime,
        morale_states=runtime.states,
        unit_weapons=unit_weapons,
        unit_sensor_attachments=unit_sensor_attachments,
        unit_sensors=unit_sensors,
        equipment_resolutions=equipment_resolutions,
        loadout_builder=loadout_builder,
        tactical_targeting=TacticalTargetingRuntime(
            sensing_aware_standoff_enabled=True,
            unit_sides={
                uid: (u.side if isinstance(u.side, str) else u.side.value)
                for uid, u in units_by_id.items()
            },
        ),
        stockpile_manager=stockpile_manager,
    )


def _make_subclass_pair(class_name: str) -> list[Unit]:
    """Build two non-default units for one allowlisted concrete unit class."""
    crew_0 = [
        CrewMember(
            member_id=f"{class_name}_0_p0",
            role=CrewRole.COMMANDER,
            skill=SkillLevel.VETERAN,
            experience=0.85,
            injury=InjuryState.HEALTHY,
            fatigue=0.15,
        ),
        CrewMember(
            member_id=f"{class_name}_0_p1",
            role=CrewRole.GUNNER,
            skill=SkillLevel.TRAINED,
            experience=0.55,
            injury=InjuryState.MINOR_WOUND,
            fatigue=0.35,
        ),
    ]
    crew_1 = [
        CrewMember(
            member_id=f"{class_name}_1_p0",
            role=CrewRole.DRIVER,
            skill=SkillLevel.ELITE,
            experience=0.92,
            injury=InjuryState.HEALTHY,
            fatigue=0.05,
        ),
    ]
    eq_0 = [
        EquipmentItem(
            equipment_id=f"{class_name}_0_eq0",
            name="Powerpack Drive",
            category=EquipmentCategory.PROPULSION,
            condition=0.82,
            reliability=0.95,
            operational=True,
            weight_kg=12000.0,
            temperature_range=(-30.0, 55.0),
        ),
        EquipmentItem(
            equipment_id=f"{class_name}_0_eq1",
            name="Field Radio",
            category=EquipmentCategory.COMMUNICATION,
            condition=0.6,
            reliability=0.9,
            operational=False,
            weight_kg=18.0,
            temperature_range=(-20.0, 50.0),
        ),
    ]
    eq_1 = [
        EquipmentItem(
            equipment_id=f"{class_name}_1_eq0",
            name="Armor Kit",
            category=EquipmentCategory.PROTECTION,
            condition=0.91,
            reliability=0.98,
            operational=True,
            weight_kg=4500.0,
            temperature_range=(-40.0, 60.0),
        ),
    ]
    if class_name == "Unit":
        return [
            Unit(
                entity_id="u_base_0",
                position=Position(100.0, 200.0, 10.0),
                name="Base 0",
                unit_type="base_inf",
                side="blue",
                domain=Domain.GROUND,
                heading=1.25,
                speed=4.0,
                max_speed=9.0,
                training_level=0.75,
                weight_tons=12.5,
                personnel=crew_0,
                equipment=eq_0,
            ),
            Unit(
                entity_id="u_base_1",
                position=Position(300.0, 400.0, 12.0),
                name="Base 1",
                unit_type="base_inf",
                side="blue",
                domain=Domain.GROUND,
                heading=2.1,
                speed=3.0,
                max_speed=9.0,
                training_level=0.65,
                weight_tons=11.0,
                personnel=crew_1,
                equipment=eq_1,
            ),
        ]
    if class_name == "GroundUnit":
        return [
            GroundUnit(
                entity_id="u_ground_0",
                position=Position(1000.0, 2000.0, 15.0),
                name="Tank Alpha",
                unit_type="m1a2_custom",
                side="blue",
                heading=0.5,
                speed=12.0,
                max_speed=18.0,
                training_level=0.88,
                weight_tons=66.8,
                personnel=crew_0,
                equipment=eq_0,
                ground_type=GroundUnitType.ARMOR,
                posture=Posture.DUG_IN,
                mounted=False,
                dug_in_time=420.0,
                armor_front=720.0,
                armor_side=310.0,
                armor_type="composite",
                fuel_remaining=0.73,
            ),
            GroundUnit(
                entity_id="u_ground_1",
                position=Position(1400.0, 2200.0, 17.0),
                name="Tank Bravo",
                unit_type="m1a2_custom",
                side="blue",
                heading=1.1,
                speed=10.0,
                max_speed=18.0,
                training_level=0.79,
                weight_tons=66.8,
                personnel=crew_1,
                equipment=eq_1,
                ground_type=GroundUnitType.MECHANIZED_INFANTRY,
                posture=Posture.DEFENSIVE,
                mounted=True,
                dug_in_time=120.0,
                armor_front=550.0,
                armor_side=240.0,
                armor_type="reactive",
                fuel_remaining=0.84,
            ),
        ]
    if class_name == "AerialUnit":
        return [
            AerialUnit(
                entity_id="u_air_0",
                position=Position(5000.0, 6000.0, 6500.0),
                name="Viper 1",
                unit_type="f16_custom",
                side="blue",
                heading=3.14,
                speed=240.0,
                max_speed=580.0,
                training_level=0.91,
                weight_tons=19.2,
                personnel=crew_0,
                equipment=eq_0,
                aerial_type=AerialUnitType.FIGHTER,
                flight_state=FlightState.AIRBORNE,
                air_posture=AirPosture.ON_STATION,
                altitude=6500.0,
                fuel_remaining=0.61,
                service_ceiling=15240.0,
                data_link_range=220000.0,
                data_link_active=True,
                loiter_time_remaining=2100.0,
            ),
            AerialUnit(
                entity_id="u_air_1",
                position=Position(5500.0, 6200.0, 7200.0),
                name="Viper 2",
                unit_type="f16_custom",
                side="blue",
                heading=2.9,
                speed=250.0,
                max_speed=580.0,
                training_level=0.86,
                weight_tons=19.2,
                personnel=crew_1,
                equipment=eq_1,
                aerial_type=AerialUnitType.ATTACK,
                flight_state=FlightState.HOVERING,
                air_posture=AirPosture.RETURNING,
                altitude=7200.0,
                fuel_remaining=0.34,
                service_ceiling=14000.0,
                data_link_range=180000.0,
                data_link_active=False,
                loiter_time_remaining=450.0,
            ),
        ]
    if class_name == "NavalUnit":
        return [
            NavalUnit(
                entity_id="u_naval_0",
                position=Position(12000.0, 3000.0, 0.0),
                name="DDG Alpha",
                unit_type="ddg_custom",
                side="blue",
                heading=1.57,
                speed=11.0,
                max_speed=16.0,
                training_level=0.87,
                weight_tons=9200.0,
                personnel=crew_0,
                equipment=eq_0,
                naval_type=NavalUnitType.DESTROYER,
                hull_integrity=0.86,
                draft=9.4,
                displacement=9200.0,
                fuel_capacity=1400.0,
                fuel_remaining=0.77,
                naval_posture=NavalPosture.BATTLE_STATIONS,
                depth=0.0,
                max_depth=0.0,
                noise_signature_base=118.0,
                is_submarine=False,
            ),
            NavalUnit(
                entity_id="u_naval_1",
                position=Position(13500.0, 3400.0, 0.0),
                name="FFG Bravo",
                unit_type="ffg_custom",
                side="blue",
                heading=1.7,
                speed=12.0,
                max_speed=17.0,
                training_level=0.83,
                weight_tons=4200.0,
                personnel=crew_1,
                equipment=eq_1,
                naval_type=NavalUnitType.FRIGATE,
                hull_integrity=0.91,
                draft=7.5,
                displacement=4200.0,
                fuel_capacity=900.0,
                fuel_remaining=0.68,
                naval_posture=NavalPosture.UNDERWAY,
                depth=0.0,
                max_depth=0.0,
                noise_signature_base=112.0,
                is_submarine=False,
            ),
        ]
    if class_name == "NavalUnitSubmarine":
        return [
            NavalUnit(
                entity_id="u_sub_0",
                position=Position(12000.0, 3000.0, -140.0),
                name="SSN Alpha",
                unit_type="ssn_custom",
                side="blue",
                heading=1.57,
                speed=8.0,
                max_speed=15.0,
                training_level=0.93,
                weight_tons=7800.0,
                personnel=crew_0,
                equipment=eq_0,
                naval_type=NavalUnitType.SSN,
                hull_integrity=0.94,
                draft=9.8,
                displacement=7800.0,
                fuel_capacity=1000.0,
                fuel_remaining=0.99,
                naval_posture=NavalPosture.UNDERWAY,
                depth=140.0,
                max_depth=400.0,
                noise_signature_base=94.0,
                is_submarine=True,
            ),
            NavalUnit(
                entity_id="u_sub_1",
                position=Position(13500.0, 3400.0, -200.0),
                name="SSK Bravo",
                unit_type="ssk_custom",
                side="blue",
                heading=1.7,
                speed=6.0,
                max_speed=12.0,
                training_level=0.88,
                weight_tons=3200.0,
                personnel=crew_1,
                equipment=eq_1,
                naval_type=NavalUnitType.SSK,
                hull_integrity=0.89,
                draft=6.4,
                displacement=3200.0,
                fuel_capacity=600.0,
                fuel_remaining=0.72,
                naval_posture=NavalPosture.BATTLE_STATIONS,
                depth=200.0,
                max_depth=350.0,
                noise_signature_base=88.0,
                is_submarine=True,
            ),
        ]
    if class_name == "AirDefenseUnit":
        return [
            AirDefenseUnit(
                entity_id="u_ad_0",
                position=Position(2000.0, 8000.0, 40.0),
                name="Patriot 1",
                unit_type="patriot_custom",
                side="blue",
                heading=0.2,
                speed=0.0,
                max_speed=14.0,
                training_level=0.89,
                weight_tons=32.0,
                personnel=crew_0,
                equipment=eq_0,
                ad_type=ADUnitType.SAM_LONG,
                radar_state=RadarState.TRACK,
                min_engagement_altitude=60.0,
                max_engagement_altitude=24000.0,
                max_engagement_range=160000.0,
                ready_missiles=6,
                reload_time=1200.0,
            ),
            AirDefenseUnit(
                entity_id="u_ad_1",
                position=Position(2500.0, 8200.0, 42.0),
                name="Patriot 2",
                unit_type="patriot_custom",
                side="blue",
                heading=0.4,
                speed=0.0,
                max_speed=14.0,
                training_level=0.81,
                weight_tons=32.0,
                personnel=crew_1,
                equipment=eq_1,
                ad_type=ADUnitType.SAM_MEDIUM,
                radar_state=RadarState.EMCON,
                min_engagement_altitude=30.0,
                max_engagement_altitude=15000.0,
                max_engagement_range=45000.0,
                ready_missiles=4,
                reload_time=900.0,
            ),
        ]
    if class_name == "SupportUnit":
        return [
            SupportUnit(
                entity_id="u_sup_0",
                position=Position(400.0, 900.0, 5.0),
                name="HEMTT 1",
                unit_type="hemtt_custom",
                side="blue",
                heading=0.8,
                speed=14.0,
                max_speed=22.0,
                training_level=0.72,
                weight_tons=28.0,
                personnel=crew_0,
                equipment=eq_0,
                support_type=SupportUnitType.LOGISTICS_TRUCK,
                cargo_capacity_tons=18.5,
                cargo_current_tons=11.25,
            ),
            SupportUnit(
                entity_id="u_sup_1",
                position=Position(600.0, 950.0, 6.0),
                name="HEMTT 2",
                unit_type="hemtt_custom",
                side="blue",
                heading=0.9,
                speed=13.0,
                max_speed=22.0,
                training_level=0.74,
                weight_tons=26.0,
                personnel=crew_1,
                equipment=eq_1,
                support_type=SupportUnitType.MAINTENANCE,
                cargo_capacity_tons=15.0,
                cargo_current_tons=6.75,
            ),
        ]
    raise AssertionError(f"Unhandled class_name {class_name!r}")


class TestAllAllowlistedSubclassesRoundtrip:
    """Every allowlisted concrete Unit subclass survives aggregate/checkpoint/disaggregate."""

    @pytest.mark.parametrize(
        ("variant", "class_name"),
        (
            *((name, name) for name in ALLOWED_AGGREGATION_UNIT_CLASSES),
            ("NavalUnitSubmarine", "NavalUnit"),
        ),
    )
    def test_exact_subclass_fields_ordering_and_zero_rng_consumption(
        self,
        variant: str,
        class_name: str,
    ) -> None:
        units = _make_subclass_pair(variant)
        expected_cls = ALLOWED_AGGREGATION_UNIT_CLASSES[class_name]
        original_states = {u.entity_id: copy.deepcopy(u.get_state()) for u in units}
        expected_order = [u.entity_id for u in units]

        rng = _rng(77)
        rng_before = copy.deepcopy(rng.bit_generator.state)
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=rng, event_bus=EventBus())
        ctx = _make_equipped_ctx({"blue": list(units)})

        agg = engine.aggregate(expected_order, ctx)
        assert agg is not None
        assert [u.entity_id for u in ctx.units_by_side["blue"]] == [agg.aggregate_id]

        # JSON round-trip of AggregationEngine state while aggregated.
        wire = json.loads(json.dumps(engine.get_state()))
        reloaded = AggregationEngine(config=cfg, rng=rng, event_bus=EventBus())
        reloaded.set_state(wire)
        assert reloaded.get_state() == engine.get_state()

        restored_ids = reloaded.disaggregate(agg.aggregate_id, ctx)
        assert restored_ids == expected_order
        assert [u.entity_id for u in ctx.units_by_side["blue"]] == expected_order

        for restored in ctx.units_by_side["blue"]:
            assert type(restored) is expected_cls
            assert restored.get_state() == original_states[restored.entity_id]

        # Zero RNG draws across aggregate, checkpoint round-trip, and disaggregate.
        assert rng.bit_generator.state == rng_before


class TestWeaponSensorSupplyAttachmentsRoundtrip:
    """Live weapon, sensor, and supply attachments survive aggregation round-trips."""

    def test_live_weapon_sensor_and_supply_state_and_equipment_links_roundtrip(
        self,
    ) -> None:
        unit_loader, loadout_builder = _real_loadout_builder()
        unit_rng = _rng(123)
        units = [
            unit_loader.create_unit(
                "m1a2",
                f"blue_m1a2_{i}",
                Position(float(i * 500), 1000.0, 0.0),
                "blue",
                rng=unit_rng,
            )
            for i in range(2)
        ]
        stockpile = StockpileManager(EventBus(), _rng(124))
        for idx, unit in enumerate(units):
            inv = SupplyInventory()
            inv.add(SupplyClass.CLASS_III, "diesel", 800.0 - idx * 150.0)
            inv.add(SupplyClass.CLASS_V, "120mm_apfsds", 36.0 - idx * 6.0)
            stockpile.register_unit_inventory(
                unit.entity_id,
                inv,
                max_supplies={
                    int(SupplyClass.CLASS_III): {"diesel": 1000.0},
                    int(SupplyClass.CLASS_V): {"120mm_apfsds": 42.0},
                },
            )

        ctx = _make_equipped_ctx(
            {"blue": list(units)},
            loadout_builder=loadout_builder,
            stockpile_manager=stockpile,
        )

        # Mutate live weapon ammo/maintenance/cooldown and equipment/sensor condition.
        u0_weapons = ctx.unit_weapons["blue_m1a2_0"]
        assert len(u0_weapons) >= 1
        main_gun = u0_weapons[0].weapon
        first_ammo = next(iter(main_gun.ammo_state.rounds_by_type))
        assert main_gun.fire(first_ammo)
        assert main_gun.fire(first_ammo)
        main_gun.last_fire_time_s = 50.0
        main_gun.equipment.condition = 0.68

        u0_sensors = ctx.unit_sensor_attachments["blue_m1a2_0"]
        assert len(u0_sensors) >= 1
        u0_sensors[0].sensor.equipment.condition = 0.77

        # Capture exact baselines before aggregation.
        expected_unit_states = {
            u.entity_id: copy.deepcopy(u.get_state()) for u in units
        }
        expected_weapon_states = {
            uid: [att.weapon.get_state() for att in atts]
            for uid, atts in ctx.unit_weapons.items()
        }
        expected_sensor_states = {
            uid: [att.sensor.get_state() for att in atts]
            for uid, atts in ctx.unit_sensor_attachments.items()
        }
        expected_supply_states = {
            u.entity_id: copy.deepcopy(
                stockpile.get_unit_inventory(u.entity_id).get_state(),
            )
            for u in units
        }
        expected_supply_ratios = {
            u.entity_id: stockpile.get_supply_state(u.entity_id)
            for u in units
        }

        agg_rng = _rng(999)
        rng_before = copy.deepcopy(agg_rng.bit_generator.state)
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=agg_rng, event_bus=EventBus())

        agg = engine.aggregate(["blue_m1a2_0", "blue_m1a2_1"], ctx)
        assert agg is not None
        assert set(ctx.unit_weapons) == {agg.aggregate_id}
        assert ctx.unit_weapons[agg.aggregate_id] == ()
        assert stockpile.has_unit_inventory(agg.aggregate_id)
        assert not stockpile.has_unit_inventory("blue_m1a2_0")
        assert not stockpile.has_unit_inventory("blue_m1a2_1")

        # JSON serialize and reload engine state before disaggregating.
        wire = json.loads(json.dumps(engine.get_state()))
        engine.set_state(wire)

        restored_ids = engine.disaggregate(agg.aggregate_id, ctx)
        assert restored_ids == ["blue_m1a2_0", "blue_m1a2_1"]
        assert not stockpile.has_unit_inventory(agg.aggregate_id)

        for unit in ctx.units_by_side["blue"]:
            uid = unit.entity_id
            assert type(unit) is GroundUnit
            assert unit.get_state() == expected_unit_states[uid]
            # Weapon states & exact live equipment object links.
            restored_w = ctx.unit_weapons[uid]
            assert [att.weapon.get_state() for att in restored_w] == expected_weapon_states[uid]
            for att in restored_w:
                assert att.weapon.equipment is unit.equipment[att.source_equipment_index]
            # Sensor states & exact live equipment object links.
            restored_s = ctx.unit_sensor_attachments[uid]
            assert [att.sensor.get_state() for att in restored_s] == expected_sensor_states[uid]
            for att in restored_s:
                assert att.sensor.equipment is unit.equipment[att.source_equipment_index]
            # Supply inventory & supply state fraction.
            assert stockpile.get_unit_inventory(uid).get_state() == expected_supply_states[uid]
            assert stockpile.get_supply_state(uid) == pytest.approx(expected_supply_ratios[uid])

        assert agg_rng.bit_generator.state == rng_before

    def test_missile_weapon_states_roundtrip_on_air_defense_units(self) -> None:
        unit_loader, loadout_builder = _real_loadout_builder()
        unit_rng = _rng(321)
        units = [
            unit_loader.create_unit(
                "patriot",
                f"blue_patriot_{i}",
                Position(float(i * 400), 2000.0, 0.0),
                "blue",
                rng=unit_rng,
            )
            for i in range(2)
        ]
        ctx = _make_equipped_ctx(
            {"blue": list(units)},
            loadout_builder=loadout_builder,
        )
        # Mutate missile states and ready_missiles on the first Patriot battery.
        u0 = units[0]
        assert isinstance(u0, AirDefenseUnit)
        u0.ready_missiles = max(0, u0.ready_missiles - 1)
        u0.radar_state = RadarState.EMCON
        w0 = ctx.unit_weapons["blue_patriot_0"][0].weapon
        if w0.ammo_state.missiles:
            w0.ammo_state.missiles[0].status = "launched"
            w0.ammo_state.missiles[0].ready_time = 125.0
        else:
            ammo_id = next(iter(w0.ammo_state.rounds_by_type))
            assert w0.fire(ammo_id)
            w0.last_fire_time_s = 90.0
        expected_w0_state = copy.deepcopy(w0.get_state())
        expected_u0_state = copy.deepcopy(u0.get_state())

        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(55), event_bus=EventBus())
        agg = engine.aggregate(["blue_patriot_0", "blue_patriot_1"], ctx)
        assert agg is not None
        engine.set_state(json.loads(json.dumps(engine.get_state())))
        engine.disaggregate(agg.aggregate_id, ctx)

        restored_u0 = ctx.units_by_side["blue"][0]
        assert type(restored_u0) is AirDefenseUnit
        assert restored_u0.get_state() == expected_u0_state
        assert ctx.unit_weapons["blue_patriot_0"][0].weapon.get_state() == expected_w0_state


class TestProportionalAttritionAndMovement:
    """Proportional combat attrition and proxy movement apply deterministically."""

    def test_attrition_and_displacement_apply_proportionally_without_rng(self) -> None:
        unit_loader, loadout_builder = _real_loadout_builder()
        unit_rng = _rng(444)
        units = [
            unit_loader.create_unit(
                "m1a2",
                f"blue_m1a2_{i}",
                Position(float(1000 + i * 200), 2000.0, 10.0),
                "blue",
                rng=unit_rng,
            )
            for i in range(2)
        ]
        # Give unequal crew counts to verify deterministic largest-remainder allocation.
        units[0].personnel = units[0].personnel[:4]
        units[1].personnel = units[1].personnel[:2]
        stockpile = StockpileManager(EventBus(), _rng(445))
        for unit in units:
            inv = SupplyInventory()
            inv.add(SupplyClass.CLASS_III, "diesel", 600.0)
            stockpile.register_unit_inventory(
                unit.entity_id,
                inv,
                max_supplies={int(SupplyClass.CLASS_III): {"diesel": 1000.0}},
            )
        ctx = _make_equipped_ctx(
            {"blue": list(units)},
            loadout_builder=loadout_builder,
            stockpile_manager=stockpile,
        )
        initial_ammo_0 = sum(
            ctx.unit_weapons["blue_m1a2_0"][0].weapon.ammo_state.rounds_by_type.values(),
        )
        initial_pos_0 = units[0].position
        initial_pos_1 = units[1].position

        agg_rng = _rng(88)
        rng_before = copy.deepcopy(agg_rng.bit_generator.state)
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=agg_rng, event_bus=EventBus())
        agg = engine.aggregate(["blue_m1a2_0", "blue_m1a2_1"], ctx)
        assert agg is not None

        # Translate proxy position and sync before applying attrition.
        proxy = ctx.units_by_side["blue"][0]
        delta = (500.0, -250.0, 5.0)
        proxy.position = Position(
            proxy.position.easting + delta[0],
            proxy.position.northing + delta[1],
            proxy.position.altitude + delta[2],
        )
        engine.sync_proxy_positions(ctx)

        updated = engine.apply_aggregate_losses(
            agg.aggregate_id,
            ctx,
            personnel_loss_fraction=0.5,
            equipment_degradation_fraction=0.25,
            ammo_expenditure_fraction=0.25,
            supply_loss_fraction=0.4,
        )
        # 6 total effective personnel * 0.5 = 3 lost -> 2 from u0 (4), 1 from u1 (2).
        assert updated.aggregate_personnel == 3
        assert updated.attrition == AggregationAttrition(
            personnel_loss_fraction=0.5,
            equipment_degradation_fraction=0.25,
            ammo_expenditure_fraction=0.25,
            supply_loss_fraction=0.4,
        )

        # Survives JSON round-trip before disaggregation.
        engine.set_state(json.loads(json.dumps(engine.get_state())))
        engine.disaggregate(agg.aggregate_id, ctx)

        r0, r1 = ctx.units_by_side["blue"]
        assert type(r0) is GroundUnit and type(r1) is GroundUnit
        assert r0.position == Position(
            initial_pos_0.easting + delta[0],
            initial_pos_0.northing + delta[1],
            initial_pos_0.altitude + delta[2],
        )
        assert r1.position == Position(
            initial_pos_1.easting + delta[0],
            initial_pos_1.northing + delta[1],
            initial_pos_1.altitude + delta[2],
        )
        assert sum(1 for m in r0.personnel if m.is_effective()) == 2
        assert sum(1 for m in r1.personnel if m.is_effective()) == 1
        assert r0.equipment[0].condition == pytest.approx(0.75)
        w0 = ctx.unit_weapons["blue_m1a2_0"][0].weapon
        assert sum(w0.ammo_state.rounds_by_type.values()) < initial_ammo_0
        assert w0.get_state()["rounds_since_maintenance"] > 0
        assert w0.equipment.condition == pytest.approx(0.75)
        assert stockpile.get_unit_inventory("blue_m1a2_0").get_state()["items"][
            str(int(SupplyClass.CLASS_III))
        ]["diesel"] == pytest.approx(360.0)
        assert agg_rng.bit_generator.state == rng_before

    def test_total_attrition_marks_disaggregated_units_destroyed_coherently(self) -> None:
        units = _make_subclass_pair("GroundUnit")
        ctx = _make_equipped_ctx({"blue": list(units)})
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(17), event_bus=EventBus())
        agg = engine.aggregate(["u_ground_0", "u_ground_1"], ctx)
        assert agg is not None

        engine.apply_aggregate_losses(
            agg.aggregate_id,
            ctx,
            personnel_loss_fraction=1.0,
            equipment_degradation_fraction=1.0,
        )
        engine.disaggregate(agg.aggregate_id, ctx)

        roster = {u.entity_id: u for u in ctx.units_by_side["blue"]}
        for unit in roster.values():
            assert type(unit) is GroundUnit
            assert unit.status is UnitStatus.DESTROYED
            assert not any(m.is_effective() for m in unit.personnel)
            assert all(not eq.operational and eq.condition == 0.0 for eq in unit.equipment)
        ctx.morale_runtime.validate_bindings(roster)


class TestFailClosedValidationAndAtomicity:
    """Malformed snapshots, unknown classes, duplicates, and uncoordinated owners fail closed."""

    @pytest.mark.parametrize(
        ("mutation", "error_match"),
        (
            ("unknown_unit_class", "Unknown aggregation unit_class"),
            ("extra_unit_key", "key topology"),
            ("invalid_subclass_field", "dug_in_time"),
            ("nan_position", "finite numbers"),
            ("bool_personnel_role", "strict integer"),
            ("duplicate_personnel_id", "duplicate personnel member_id"),
            ("duplicate_equipment_id", "duplicate equipment_id"),
            ("duplicate_constituent_id", "not disjoint"),
            ("duplicate_original_index", "not unique"),
            ("side_mismatch", "original_side"),
            ("bad_attrition_fraction", "personnel_loss_fraction"),
            ("malformed_supply_exceeds_max", "exceeds maximum"),
            ("weapon_without_equipment", "without any equipment"),
        ),
    )
    def test_set_state_rejects_corrupted_snapshots_atomically(
        self,
        mutation: str,
        error_match: str,
    ) -> None:
        units = _make_subclass_pair("GroundUnit")
        stockpile = StockpileManager(EventBus(), _rng(20))
        for unit in units:
            inv = SupplyInventory()
            inv.add(SupplyClass.CLASS_III, "diesel", 500.0)
            stockpile.register_unit_inventory(
                unit.entity_id,
                inv,
                max_supplies={int(SupplyClass.CLASS_III): {"diesel": 1000.0}},
            )
        ctx = _make_equipped_ctx(
            {"blue": list(units)},
            stockpile_manager=stockpile,
        )
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(19), event_bus=EventBus())
        agg = engine.aggregate(["u_ground_0", "u_ground_1"], ctx)
        assert agg is not None
        valid_state = engine.get_state()
        corrupted = copy.deepcopy(valid_state)
        agg_entry = corrupted["aggregates"][agg.aggregate_id]
        snap0 = agg_entry["snapshots"][0]

        if mutation == "unknown_unit_class":
            snap0["unit_state"]["unit_class"] = "os.system"
        elif mutation == "extra_unit_key":
            snap0["unit_state"]["forged_key"] = 123
        elif mutation == "invalid_subclass_field":
            snap0["unit_state"]["dug_in_time"] = -10.0
        elif mutation == "nan_position":
            snap0["unit_state"]["position"] = [float("nan"), 0.0, 0.0]
        elif mutation == "bool_personnel_role":
            snap0["unit_state"]["personnel"][0]["role"] = True
        elif mutation == "duplicate_personnel_id":
            snap0["unit_state"]["personnel"][1]["member_id"] = (
                snap0["unit_state"]["personnel"][0]["member_id"]
            )
        elif mutation == "duplicate_equipment_id":
            snap0["unit_state"]["equipment"][1]["equipment_id"] = (
                snap0["unit_state"]["equipment"][0]["equipment_id"]
            )
        elif mutation == "duplicate_constituent_id":
            agg_entry["snapshots"][1]["unit_state"]["entity_id"] = (
                snap0["unit_state"]["entity_id"]
            )
        elif mutation == "duplicate_original_index":
            agg_entry["snapshots"][1]["original_index"] = snap0["original_index"]
        elif mutation == "side_mismatch":
            snap0["original_side"] = "red"
        elif mutation == "bad_attrition_fraction":
            agg_entry["attrition"]["personnel_loss_fraction"] = 1.5
        elif mutation == "malformed_supply_exceeds_max":
            snap0["supply_inventory"]["items"][str(int(SupplyClass.CLASS_III))][
                "diesel"
            ] = 1500.0
        elif mutation == "weapon_without_equipment":
            snap0["unit_state"]["equipment"] = []
            snap0["weapon_states"] = [{"weapon_id": "m256"}]

        with pytest.raises(ValueError, match=error_match):
            engine.set_state(corrupted)
        assert engine.get_state() == valid_state

    def test_rejects_unallowlisted_unit_subclass_before_mutation(self) -> None:
        class CustomUnit(GroundUnit):
            pass

        units = [
            CustomUnit(
                entity_id=f"custom_{i}",
                position=Position(float(i * 100), 0.0, 0.0),
                side="blue",
                unit_type="custom",
            )
            for i in range(2)
        ]
        ctx = _make_equipped_ctx({"blue": list(units)})
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(21), event_bus=EventBus())
        roster_before = tuple(ctx.units_by_side["blue"])
        morale_before = copy.deepcopy(ctx.morale_runtime.get_state())

        with pytest.raises(ValueError, match="Unknown aggregation unit_class"):
            engine.aggregate(["custom_0", "custom_1"], ctx)

        assert tuple(ctx.units_by_side["blue"]) == roster_before
        assert ctx.morale_runtime.get_state() == morale_before
        assert engine.active_aggregates == {}

    def test_rejects_populated_ato_and_roe_owners_while_allowing_empty_owners(
        self,
    ) -> None:
        units = _make_subclass_pair("GroundUnit")
        ctx = _make_equipped_ctx({"blue": list(units)})
        ctx.ato_engine = ATOPlanningEngine(EventBus())
        ctx.roe_engine = RoeEngine(EventBus())
        cfg = AggregationConfig(enable_aggregation=True, min_units_to_aggregate=2)
        engine = AggregationEngine(config=cfg, rng=_rng(23), event_bus=EventBus())

        # Empty ATO/ROE owners allow aggregation cleanly.
        agg = engine.aggregate(["u_ground_0", "u_ground_1"], ctx)
        assert agg is not None
        engine.disaggregate(agg.aggregate_id, ctx)

        # Populating ATO or ROE rejects atomically before mutating roster/morale.
        ctx.ato_engine.register_aircraft(AircraftAvailability(unit_id="u_ground_0"))
        roster_before = tuple(ctx.units_by_side["blue"])
        with pytest.raises(ValueError, match="ato_engine"):
            engine.aggregate(["u_ground_0", "u_ground_1"], ctx)
        assert tuple(ctx.units_by_side["blue"]) == roster_before

        ctx.ato_engine = ATOPlanningEngine(EventBus())
        ctx.roe_engine.set_unit_roe("u_ground_0", RoeLevel.WEAPONS_HOLD)
        with pytest.raises(ValueError, match="roe_engine"):
            engine.aggregate(["u_ground_0", "u_ground_1"], ctx)
        assert tuple(ctx.units_by_side["blue"]) == roster_before
