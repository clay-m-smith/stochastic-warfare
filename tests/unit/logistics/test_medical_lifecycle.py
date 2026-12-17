"""Unit tests for Phase 125 / REM-038 medical configuration, Class VIII, and lifecycle."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from stochastic_warfare.combat.damage import CasualtyResult, DamageResult, DamageType
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import CrewMember, CrewRole, InjuryState, SkillLevel
from stochastic_warfare.logistics.config import (
    EvacuationAssetConfig,
    EvacuationMode,
    EvacuationRouteConfig,
    LogisticsConfig,
    MedicalFacilityConfig,
    MedicalLogisticsConfig,
    TriagePolicy,
)
from stochastic_warfare.logistics.events import (
    CasualtyEvacuatedEvent,
    SupplyDepletedEvent,
)
from stochastic_warfare.logistics.medical import (
    CasualtyAdmittedEvent,
    CasualtyDiedOfWoundsEvent,
    MedicalCapacityOverflowEvent,
    MedicalConfig,
    MedicalEngine,
    MedicalEvacuationFailedEvent,
    MedicalFacility,
    MedicalFacilityLoader,
    MedicalFacilityType,
    MedicalSupplyShortageEvent,
    _compute_golden_hour_dow_probability,
)
from stochastic_warfare.logistics.stockpile import (
    CLASS_VIII_SUPPLY_CLASS,
    DepotType,
    StockpileManager,
)
from stochastic_warfare.logistics.supply_classes import SupplyInventory, SupplyItemLoader

_TS = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
_DATA_DIR = Path(__file__).resolve().parents[3] / "data"


def _supply_loader() -> SupplyItemLoader:
    loader = SupplyItemLoader(_DATA_DIR / "logistics" / "supply_items")
    loader.load_all()
    return loader


def _facility_loader() -> MedicalFacilityLoader:
    loader = MedicalFacilityLoader(_DATA_DIR / "logistics" / "medical_facilities")
    loader.load_all()
    return loader


def _make_stockpile(
    bus: EventBus,
    rng,
    depot_items: dict[str, float] | None = None,
    *,
    depot_id: str = "blue_med_depot",
    side: str = "blue",
    condition: float = 1.0,
) -> StockpileManager:
    loader = _supply_loader()
    mgr = StockpileManager(bus, rng, loader=loader)
    inv = SupplyInventory()
    for item_id, qty in (depot_items or {}).items():
        inv.add(CLASS_VIII_SUPPLY_CLASS, item_id, qty)
    mgr.create_depot(
        depot_id=depot_id,
        position=Position(500.0, 500.0, 0.0),
        depot_type=DepotType.SUPPLY_POINT,
        side=side,
        initial_inventory=inv,
        capacity_tons=100.0,
        throughput_tons_per_hour=20.0,
        condition=condition,
    )
    return mgr


def _make_squad(
    unit_id: str = "blue_squad_0",
    *,
    pos: Position = Position(1000.0, 1000.0, 0.0),
    with_medic: bool = True,
    n_riflemen: int = 4,
) -> Unit:
    crew = [
        CrewMember(f"{unit_id}_cdr", CrewRole.COMMANDER, SkillLevel.EXPERIENCED, 0.5),
    ]
    for idx in range(n_riflemen):
        crew.append(
            CrewMember(f"{unit_id}_r{idx}", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5),
        )
    if with_medic:
        crew.append(CrewMember(f"{unit_id}_med", CrewRole.MEDIC, SkillLevel.TRAINED, 0.5))
    unit = Unit(
        entity_id=unit_id,
        position=pos,
        name=unit_id,
        unit_type="us_rifle_squad",
        side="blue",
        domain=Domain.GROUND,
        status=UnitStatus.ACTIVE,
    )
    unit.personnel = crew
    return unit


def _base_runtime_medical_config(
    *,
    triage_policy: str = "STANDARD_NATO",
    aid_capacity: int = 10,
    aid_staff: int = 4,
    hosp_capacity: int = 20,
    hosp_staff: int = 6,
    include_field_hospital: bool = True,
    asset_capacity: int = 4,
    asset_speed_mps: float = 20.0,
    loading_delay_seconds: float = 0.0,
    route_condition: float = 1.0,
    rtd_minor: float = 1.0,
    rtd_serious: float = 1.0,
    rtd_critical: float = 0.5,
    prehospital_dow_critical: float = 0.35,
    prehospital_dow_serious: float = 0.08,
) -> MedicalLogisticsConfig:
    facilities = [
        MedicalFacilityConfig(
            facility_id="blue_aid_1",
            side="blue",
            facility_type="AID_STATION",
            position=[1000.0, 1000.0, 0.0],
            capacity=aid_capacity,
            staff_count=aid_staff,
            supply_depot_id="blue_med_depot",
        ),
    ]
    assets = [
        EvacuationAssetConfig(
            asset_id="blue_amb_1",
            side="blue",
            mode="GROUND_AMBULANCE",
            speed_mps=asset_speed_mps,
            patient_capacity=asset_capacity,
            loading_delay_seconds=loading_delay_seconds,
        ),
    ]
    routes = [
        EvacuationRouteConfig(
            route_id="poi_to_aid",
            side="blue",
            asset_id="blue_amb_1",
            to_facility_id="blue_aid_1",
            condition=route_condition,
        ),
    ]
    if include_field_hospital:
        facilities.append(
            MedicalFacilityConfig(
                facility_id="blue_csh_1",
                side="blue",
                facility_type="FIELD_HOSPITAL",
                position=[2000.0, 1000.0, 0.0],
                capacity=hosp_capacity,
                staff_count=hosp_staff,
                supply_depot_id="blue_med_depot",
            ),
        )
        routes.append(
            EvacuationRouteConfig(
                route_id="aid_to_csh",
                side="blue",
                asset_id="blue_amb_1",
                from_facility_id="blue_aid_1",
                to_facility_id="blue_csh_1",
                condition=route_condition,
            ),
        )
    return MedicalLogisticsConfig(
        enabled=True,
        triage_policy=triage_policy,
        facilities=facilities,
        evacuation_assets=assets,
        evacuation_routes=routes,
        rtd_probability_minor=rtd_minor,
        rtd_probability_serious=rtd_serious,
        rtd_probability_critical=rtd_critical,
        prehospital_dow_rate_critical_per_hour=prehospital_dow_critical,
        prehospital_dow_rate_serious_per_hour=prehospital_dow_serious,
        triage_time_hours=0.05,
    )


class TestMedicalCatalogAndSchema:
    def test_loader_loads_all_three_roles_strictly(self) -> None:
        loader = _facility_loader()
        assert loader.available_types() == ["AID_STATION", "FIELD_HOSPITAL", "REAR_HOSPITAL"]
        assert loader.get_definition("AID_STATION").default_capacity == 10
        assert loader.get_definition("FIELD_HOSPITAL").default_capacity == 50
        assert loader.get_definition("REAR_HOSPITAL").default_capacity == 150

    def test_enabled_medical_requires_enabled_logistics(self) -> None:
        med = _base_runtime_medical_config()
        with pytest.raises(ValueError, match="logistics.enabled=True"):
            LogisticsConfig(enabled=False, medical=med)

    def test_extra_keys_and_nonfinite_values_rejected(self) -> None:
        with pytest.raises(ValueError):
            MedicalFacilityConfig(
                facility_id="f1",
                side="blue",
                facility_type="AID_STATION",
                position=[0.0, 0.0],
                staff_count=1,
                supply_depot_id="d1",
                bogus_key=123,  # type: ignore[call-arg]
            )
        with pytest.raises(ValueError):
            MedicalFacilityConfig(
                facility_id="f1",
                side="blue",
                facility_type="AID_STATION",
                position=[float("nan"), 0.0],
                staff_count=1,
                supply_depot_id="d1",
            )
        with pytest.raises(ValueError, match="staff_count"):
            MedicalFacilityConfig(
                facility_id="f1",
                side="blue",
                facility_type="AID_STATION",
                position=[0.0, 0.0],
                capacity=2,
                staff_count=3,
                supply_depot_id="d1",
            )

    def test_route_must_ascend_in_role_and_stay_same_side(self) -> None:
        with pytest.raises(ValueError, match="ascend in role"):
            MedicalLogisticsConfig(
                enabled=True,
                facilities=[
                    MedicalFacilityConfig(
                        facility_id="aid",
                        side="blue",
                        facility_type="AID_STATION",
                        position=[0.0, 0.0],
                        staff_count=2,
                        supply_depot_id="d1",
                    ),
                    MedicalFacilityConfig(
                        facility_id="csh",
                        side="blue",
                        facility_type="FIELD_HOSPITAL",
                        position=[100.0, 0.0],
                        staff_count=4,
                        supply_depot_id="d1",
                    ),
                ],
                evacuation_assets=[
                    EvacuationAssetConfig(
                        asset_id="a1",
                        side="blue",
                        mode="GROUND_AMBULANCE",
                        speed_mps=10.0,
                        patient_capacity=2,
                    ),
                ],
                evacuation_routes=[
                    EvacuationRouteConfig(
                        route_id="poi",
                        side="blue",
                        asset_id="a1",
                        to_facility_id="csh",
                    ),
                    EvacuationRouteConfig(
                        route_id="bad_descend",
                        side="blue",
                        asset_id="a1",
                        from_facility_id="csh",
                        to_facility_id="aid",
                    ),
                ],
            )


class TestClassVIIIStockpileAtomicity:
    def test_atomic_debit_and_zero_partial_debit_on_shortfall(self) -> None:
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(SupplyDepletedEvent, events.append)
        rng = RNGManager(10).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(
            bus,
            rng,
            {"medical_kit_basic": 2.0, "blood_unit": 2.0, "surgical_supplies": 1.0},
        )
        # Critical requires 3.0 blood_unit -> shortfall -> ZERO debit to any item!
        shortfalls = stockpile.consume_depot_class_viii(
            "blue_med_depot",
            {"medical_kit_basic": 2.0, "blood_unit": 3.0, "surgical_supplies": 1.0},
            side="blue",
            timestamp=_TS,
        )
        assert shortfalls == {"blood_unit": pytest.approx(1.0)}
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "medical_kit_basic") == 2.0
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "blood_unit") == 2.0
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "surgical_supplies") == 1.0
        assert events == []

        # Exact consumption depletes all Class VIII and publishes SupplyDepletedEvent
        shortfalls_ok = stockpile.consume_depot_class_viii(
            "blue_med_depot",
            {"medical_kit_basic": 2.0, "blood_unit": 2.0, "surgical_supplies": 1.0},
            side="blue",
            timestamp=_TS,
        )
        assert shortfalls_ok == {}
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "blood_unit") == 0.0
        assert len(events) == 1
        assert events[0].supply_class == CLASS_VIII_SUPPLY_CLASS

    def test_wrong_side_damaged_depot_and_non_class_viii_rejected(self) -> None:
        bus = EventBus()
        rng = RNGManager(11).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(bus, rng, {"medical_kit_basic": 5.0}, condition=0.0)
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "medical_kit_basic") == 0.0
        assert stockpile.consume_depot_class_viii(
            "blue_med_depot",
            {"medical_kit_basic": 1.0},
            side="blue",
        ) == {"medical_kit_basic": 1.0}

        healthy = _make_stockpile(bus, rng, {"medical_kit_basic": 5.0}, side="red")
        assert healthy.consume_depot_class_viii(
            "blue_med_depot",
            {"medical_kit_basic": 1.0},
            side="blue",
        ) == {"medical_kit_basic": 1.0}

        with pytest.raises(ValueError, match="not CLASS_VIII"):
            healthy.consume_depot_class_viii(
                "blue_med_depot",
                {"fuel_diesel": 1.0},
                side="red",
            )


class TestGoldenHourHazardAndLifecycle:
    def test_golden_hour_hazard_is_tick_size_invariant(self) -> None:
        # Compare single 2-hour step across the 1-hour Golden Hour boundary vs 240 x 30s steps
        p_single = _compute_golden_hour_dow_probability(
            injury_time=0.0,
            t0=0.0,
            t1=2.0,
            base_rate_per_hour=0.35,
            golden_hour_hours=1.0,
            post_golden_hour_multiplier=2.0,
            care_multiplier=0.7,
        )
        survival = 1.0
        steps = 240
        dt = 2.0 / steps
        for i in range(steps):
            p_step = _compute_golden_hour_dow_probability(
                injury_time=0.0,
                t0=i * dt,
                t1=(i + 1) * dt,
                base_rate_per_hour=0.35,
                golden_hour_hours=1.0,
                post_golden_hour_multiplier=2.0,
                care_multiplier=0.7,
            )
            survival *= 1.0 - p_step
        p_multi = 1.0 - survival
        assert math.isclose(p_single, p_multi, rel_tol=1e-12, abs_tol=1e-12)
        # Verify post-Golden-Hour escalation strictly increases hazard over first hour
        p_first_hour = _compute_golden_hour_dow_probability(
            injury_time=0.0,
            t0=0.0,
            t1=1.0,
            base_rate_per_hour=0.35,
            golden_hour_hours=1.0,
            post_golden_hour_multiplier=2.0,
            care_multiplier=1.0,
        )
        p_second_hour = _compute_golden_hour_dow_probability(
            injury_time=0.0,
            t0=1.0,
            t1=2.0,
            base_rate_per_hour=0.35,
            golden_hour_hours=1.0,
            post_golden_hour_multiplier=2.0,
            care_multiplier=1.0,
        )
        assert p_second_hour > p_first_hour

    def test_runtime_owned_rejects_manual_synthetic_registration(self) -> None:
        bus = EventBus()
        rng = RNGManager(12).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(bus, rng, {"medical_kit_basic": 10.0})
        engine = MedicalEngine(
            bus,
            rng,
            runtime_config=_base_runtime_medical_config(),
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        with pytest.raises(RuntimeError, match="runtime-owned"):
            engine.register_facility(
                MedicalFacility("syn", MedicalFacilityType.AID_STATION, Position(0.0, 0.0), 5),
            )
        with pytest.raises(RuntimeError, match="runtime-owned"):
            engine.receive_casualty("u1", "m1", severity=1, facility_id="blue_aid_1")

    def test_single_commit_no_double_counting_and_multi_echelon_rtd(self) -> None:
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        rng = RNGManager(42).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(
            bus,
            rng,
            {"medical_kit_basic": 20.0, "blood_unit": 20.0, "surgical_supplies": 10.0},
        )
        rcfg = _base_runtime_medical_config(
            prehospital_dow_critical=0.0,
            prehospital_dow_serious=0.0,
            rtd_minor=1.0,
            rtd_serious=1.0,
            loading_delay_seconds=0.0,
            asset_speed_mps=100.0,
        )
        engine = MedicalEngine(
            bus,
            rng,
            config=MedicalConfig(
                rtd_probability_minor=1.0,
                rtd_probability_serious=1.0,
                triage_time_hours=0.05,
            ),
            runtime_config=rcfg,
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        unit = _make_squad("blue_sq_0", pos=Position(1000.0, 1000.0, 0.0))
        dmg = DamageResult(
            damage_type=DamageType.KINETIC,
            damage_fraction=0.4,
            penetrated=True,
            casualties=[
                CasualtyResult(member_index=1, severity="kia", cause="spall"),
                CasualtyResult(member_index=2, severity="serious", cause="spall"),
                CasualtyResult(member_index=2, severity="minor", cause="spall"),  # duplicate index ignored
                CasualtyResult(member_index=3, severity="minor", cause="spall"),
            ],
        )
        commit1 = engine.commit_battle_casualties(unit, timestamp=_TS, damage_result=dmg)
        assert commit1.kia_member_ids == ("blue_sq_0_r0",)
        assert [r.member_id for r in commit1.wounded_records] == ["blue_sq_0_r1", "blue_sq_0_r2"]
        # KIA never admitted to MedicalEngine
        with pytest.raises(KeyError):
            engine.get_casualty("blue_sq_0_r0")
        assert unit.personnel[1].injury is InjuryState.KIA
        assert unit.personnel[2].injury is InjuryState.SERIOUS_WOUND
        assert unit.personnel[3].injury is InjuryState.MINOR_WOUND

        # Re-applying the exact same CasualtyResults must NOT double-count KIA or active WIA!
        commit2 = engine.commit_battle_casualties(unit, timestamp=_TS, damage_result=dmg)
        assert commit2.kia_member_ids == ()
        assert commit2.wounded_records == ()

        # Advance logical time through Role 1 minor RTD and Role 1 -> Role 2 onward evacuation + serious RTD
        units_map = {unit.entity_id: unit}
        for step in range(1, 200):
            engine.update(
                0.1,
                timestamp=_TS,
                units_by_id=units_map,
                stockpile_manager=stockpile,
                elapsed_hours=step * 0.1,
            )

        rec_serious = engine.get_casualty("blue_sq_0_r1")
        rec_minor = engine.get_casualty("blue_sq_0_r2")
        assert rec_minor.outcome == "RTD"
        assert rec_minor.facility_id == "blue_aid_1"
        assert rec_serious.outcome == "RTD"
        assert rec_serious.facility_id == "blue_csh_1"
        assert rec_serious.stabilized_at_role1 is True
        # Authoritative Unit.personnel restored on RTD; KIA stays KIA
        assert unit.personnel[1].injury is InjuryState.KIA
        assert unit.personnel[2].injury is InjuryState.MINOR_WOUND
        assert unit.personnel[3].injury is InjuryState.HEALTHY
        # Real Class VIII consumed:
        # minor at Role 1: 1 kit; serious stabilization at Role 1: 1 kit; serious at Role 2: 1 kit + 2 blood + 0.5 surgical
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "medical_kit_basic") == pytest.approx(17.0)
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "blood_unit") == pytest.approx(18.0)
        assert stockpile.get_depot_class_viii_available("blue_med_depot", "surgical_supplies") == pytest.approx(9.5)
        event_names = [type(e).__name__ for e in events]
        assert "CasualtyEvacuatedEvent" in event_names
        assert "CasualtyAdmittedEvent" in event_names
        assert "ReturnToDutyEvent" in event_names
        assert "CasualtyTreatedEvent" in event_names
        # Verify Role 1 -> Role 2 onward evacuation event occurred
        evac_events = [e for e in events if isinstance(e, CasualtyEvacuatedEvent)]
        assert any(
            e.member_id == "blue_sq_0_r1"
            and e.from_facility_type == int(MedicalFacilityType.AID_STATION)
            and e.to_facility_type == int(MedicalFacilityType.FIELD_HOSPITAL)
            for e in evac_events
        )

    def test_reverse_mass_casualty_triage_prioritizes_minimal_under_overwhelm(self) -> None:
        bus = EventBus()
        rng = RNGManager(77).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(
            bus,
            rng,
            {"medical_kit_basic": 20.0, "blood_unit": 20.0, "surgical_supplies": 10.0},
        )
        # Single Role 2 facility with capacity=2, staff_count=1 -> overwhelmed at 2/2 (100% > 80%)
        rcfg = MedicalLogisticsConfig(
            enabled=True,
            triage_policy=TriagePolicy.REVERSE_MASS_CASUALTY.value,
            facilities=[
                MedicalFacilityConfig(
                    facility_id="blue_csh_1",
                    side="blue",
                    facility_type="FIELD_HOSPITAL",
                    position=[1000.0, 1000.0, 0.0],
                    capacity=2,
                    staff_count=1,
                    supply_depot_id="blue_med_depot",
                ),
            ],
            evacuation_assets=[
                EvacuationAssetConfig(
                    asset_id="amb",
                    side="blue",
                    mode=EvacuationMode.GROUND_AMBULANCE.value,
                    speed_mps=100.0,
                    patient_capacity=4,
                    loading_delay_seconds=0.0,
                ),
            ],
            evacuation_routes=[
                EvacuationRouteConfig(
                    route_id="r1",
                    side="blue",
                    asset_id="amb",
                    to_facility_id="blue_csh_1",
                ),
            ],
            prehospital_dow_rate_critical_per_hour=0.0,
            prehospital_dow_rate_serious_per_hour=0.0,
            triage_time_hours=0.0,
        )
        engine = MedicalEngine(
            bus,
            rng,
            config=MedicalConfig(triage_time_hours=0.0),
            runtime_config=rcfg,
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        unit = _make_squad("u_rev", pos=Position(1000.0, 1000.0, 0.0))
        dmg = DamageResult(
            damage_type=DamageType.KINETIC,
            damage_fraction=0.5,
            penetrated=True,
            casualties=[
                CasualtyResult(member_index=1, severity="critical", cause="spall"),
                CasualtyResult(member_index=2, severity="minor", cause="spall"),
            ],
        )
        engine.commit_battle_casualties(unit, timestamp=_TS, damage_result=dmg)
        engine.update(0.1, timestamp=_TS, units_by_id={unit.entity_id: unit}, elapsed_hours=0.1)
        # Under REVERSE_MASS_CASUALTY overwhelm with staff_count=1, MINIMAL gets the server first!
        assert engine.get_casualty("u_rev_r1").status == "IN_TREATMENT"
        assert engine.get_casualty("u_rev_r0").status == "AWAITING_TREATMENT"

    def test_depleted_class_viii_causes_shortage_and_pre_treatment_dow(self) -> None:
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        rng = RNGManager(99).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(bus, rng, {})  # Empty Class VIII!
        rcfg = _base_runtime_medical_config(
            include_field_hospital=False,
            prehospital_dow_critical=3.0,
        )
        engine = MedicalEngine(
            bus,
            rng,
            config=MedicalConfig(triage_time_hours=0.0),
            runtime_config=rcfg,
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        unit = _make_squad("u_dep", pos=Position(1000.0, 1000.0, 0.0), with_medic=False)
        dmg = DamageResult(
            damage_type=DamageType.KINETIC,
            damage_fraction=0.5,
            penetrated=True,
            casualties=[CasualtyResult(member_index=1, severity="critical", cause="spall")],
        )
        engine.commit_battle_casualties(unit, timestamp=_TS, damage_result=dmg)
        units_map = {unit.entity_id: unit}
        for step in range(1, 50):
            engine.update(0.2, timestamp=_TS, units_by_id=units_map, elapsed_hours=step * 0.2)
            if engine.get_casualty("u_dep_r0").outcome is not None:
                break

        rec = engine.get_casualty("u_dep_r0")
        assert rec.outcome == "DIED_OF_WOUNDS"
        assert unit.personnel[1].injury is InjuryState.KIA
        assert any(isinstance(e, MedicalSupplyShortageEvent) for e in events)
        assert any(isinstance(e, CasualtyDiedOfWoundsEvent) and e.cause == "class_viii_shortage" for e in events)

    def test_severed_route_emits_evacuation_failed_and_overflow_emits_capacity_event(self) -> None:
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        rng = RNGManager(5).get_stream(ModuleId.LOGISTICS)
        stockpile = _make_stockpile(bus, rng, {"medical_kit_basic": 10.0})
        # Severed route (condition=0.0)
        rcfg_sev = _base_runtime_medical_config(
            include_field_hospital=False,
            route_condition=0.0,
        )
        eng_sev = MedicalEngine(
            bus,
            rng,
            runtime_config=rcfg_sev,
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        unit = _make_squad("u_sev")
        eng_sev.commit_battle_casualties(
            unit,
            timestamp=_TS,
            damage_result=DamageResult(
                damage_type=DamageType.KINETIC,
                damage_fraction=0.3,
                penetrated=True,
                casualties=[CasualtyResult(member_index=1, severity="minor", cause="spall")],
            ),
        )
        assert any(isinstance(e, MedicalEvacuationFailedEvent) for e in events)

        # Capacity overflow (capacity=1, 2 casualties arriving simultaneously)
        events.clear()
        rcfg_cap = _base_runtime_medical_config(
            include_field_hospital=False,
            aid_capacity=1,
            aid_staff=1,
            loading_delay_seconds=0.0,
            asset_speed_mps=100.0,
        )
        eng_cap = MedicalEngine(
            bus,
            rng,
            runtime_config=rcfg_cap,
            facility_definitions=_facility_loader().definitions(),
            stockpile_manager=stockpile,
            supply_item_loader=_supply_loader(),
            runtime_owned=True,
        )
        unit2 = _make_squad("u_ovf", pos=Position(1000.0, 1000.0, 0.0))
        eng_cap.commit_battle_casualties(
            unit2,
            timestamp=_TS,
            damage_result=DamageResult(
                damage_type=DamageType.KINETIC,
                damage_fraction=0.4,
                penetrated=True,
                casualties=[
                    CasualtyResult(member_index=1, severity="minor", cause="spall"),
                    CasualtyResult(member_index=2, severity="minor", cause="spall"),
                ],
            ),
        )
        eng_cap.update(0.1, timestamp=_TS, units_by_id={unit2.entity_id: unit2}, elapsed_hours=0.1)
        assert any(isinstance(e, MedicalCapacityOverflowEvent) for e in events)
        assert any(isinstance(e, CasualtyAdmittedEvent) for e in events)
        assert sum(1 for r in eng_cap.all_casualties() if r.status == "AWAITING_BED") == 1
