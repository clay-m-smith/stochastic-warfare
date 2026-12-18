"""Production behavioral integration tests for Phase 125 / REM-038 automatic medical lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.dependencies import get_settings
from api.main import create_app
from stochastic_warfare.core.types import ModuleId
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.personnel import InjuryState, PersonnelManager
from stochastic_warfare.logistics.config import (
    ClassVIIIConsumptionProfileConfig,
    EvacuationAssetConfig,
    EvacuationRouteConfig,
    LogisticsConfig,
    MedicalFacilityConfig,
    MedicalLogisticsConfig,
    SupplyQuantityConfig,
    UnitLogisticsProfileConfig,
)
from stochastic_warfare.logistics.stockpile import DepotType
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.force_builder import InitialUnitConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    DepotConfig,
    ScenarioReferenceError,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
    parse_campaign_scenario_config,
)
from stochastic_warfare.simulation.scenario_loader import ScenarioLoader

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"


def _squad_profile(side: str, unit_type: str = "us_rifle_squad") -> UnitLogisticsProfileConfig:
    return UnitLogisticsProfileConfig(
        side=side,
        unit_type=unit_type,
        initial_inventory=[
            SupplyQuantityConfig(supply_class="CLASS_I", item_id="ration_mre", quantity=20.0),
        ],
        maximum_inventory=[
            SupplyQuantityConfig(supply_class="CLASS_I", item_id="ration_mre", quantity=20.0),
        ],
        idle_consumption_per_hour=[
            SupplyQuantityConfig(supply_class="CLASS_I", item_id="ration_mre", quantity=0.1),
        ],
    )


def _make_medical_battle_config(
    *,
    medical_enabled: bool = True,
    stocked_class_viii: bool = True,
    aid_capacity: int = 12,
    aid_staff: int = 6,
    hosp_capacity: int = 24,
    hosp_staff: int = 10,
    include_field_hospital: bool = True,
    evac_mode: str = "GROUND_AMBULANCE",
    evac_speed_mps: float = 20.0,
    evac_loading_delay_s: float = 60.0,
    evac_capacity: int = 8,
    route_condition: float = 1.0,
    triage_policy: str = "STANDARD_NATO",
    rtd_minor: float = 0.95,
    rtd_serious: float = 0.85,
    rtd_critical: float = 0.60,
    prehospital_dow_serious: float = 0.15,
    prehospital_dow_critical: float = 0.60,
    duration_hours: float = 24.0,
    tick_duration_seconds: float = 300.0,
    era: str = "modern",
) -> CampaignScenarioConfig:
    """Build a realistic production battle scenario exercising Role 1 & Role 2 medical care."""
    blue_depot_items: list[SupplyQuantityConfig] = []
    if stocked_class_viii:
        blue_depot_items = [
            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="medical_kit_basic", quantity=100.0),
            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="blood_unit", quantity=100.0),
            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="surgical_supplies", quantity=50.0),
        ]
    red_depot_items = [
        SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="medical_kit_basic", quantity=50.0),
        SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="blood_unit", quantity=50.0),
        SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="surgical_supplies", quantity=25.0),
    ]

    facilities = [
        MedicalFacilityConfig(
            facility_id="blue_aid_1",
            side="blue",
            facility_type="AID_STATION",
            position=[2_000.0, 5_000.0, 0.0],
            capacity=aid_capacity,
            staff_count=aid_staff,
            supply_depot_id="blue_med_depot",
        ),
    ]
    assets = [
        EvacuationAssetConfig(
            asset_id="blue_evac_1",
            side="blue",
            mode=evac_mode,
            speed_mps=evac_speed_mps,
            patient_capacity=evac_capacity,
            loading_delay_seconds=evac_loading_delay_s,
        ),
    ]
    routes = [
        EvacuationRouteConfig(
            route_id="blue_poi_to_aid",
            side="blue",
            asset_id="blue_evac_1",
            to_facility_id="blue_aid_1",
            unit_types=["us_m2a3_bradley"],
            condition=route_condition,
        ),
    ]
    if include_field_hospital:
        facilities.append(
            MedicalFacilityConfig(
                facility_id="blue_csh_1",
                side="blue",
                facility_type="FIELD_HOSPITAL",
                position=[1_000.0, 5_000.0, 0.0],
                capacity=hosp_capacity,
                staff_count=hosp_staff,
                supply_depot_id="blue_med_depot",
            ),
        )
        routes.append(
            EvacuationRouteConfig(
                route_id="blue_aid_to_csh",
                side="blue",
                asset_id="blue_evac_1",
                from_facility_id="blue_aid_1",
                to_facility_id="blue_csh_1",
                condition=route_condition,
            ),
        )

    return CampaignScenarioConfig(
        name="Phase 125 Medical Lifecycle Production Scenario",
        date="2024-06-15T12:00:00Z",
        duration_hours=duration_hours,
        latitude=32.0,
        longitude=44.0,
        era=era,
        tick_duration_seconds=tick_duration_seconds,
        tick_resolution=TickResolutionConfig(
            strategic_s=tick_duration_seconds,
            operational_s=tick_duration_seconds,
            tactical_s=tick_duration_seconds,
        ),
        terrain=TerrainConfig(
            width_m=30_000.0,
            height_m=20_000.0,
            cell_size_m=100.0,
            terrain_type="flat_desert",
        ),
        sides=[
            SideConfig(
                side="blue",
                units=[
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_000.0, 5_000.0]),
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_000.0, 5_080.0]),
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_000.0, 5_160.0]),
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_000.0, 5_240.0]),
                ],
                depots=[
                    DepotConfig(
                        depot_id="blue_med_depot",
                        position=[1_500.0, 5_000.0, 0.0],
                        depot_type=DepotType.SUPPLY_POINT.name,
                        capacity_tons=100.0,
                        throughput_tons_per_hour=20.0,
                        condition=1.0,
                        initial_inventory=blue_depot_items,
                    ),
                ],
                experience_level=0.7,
                morale_initial="STEADY",
            ),
            SideConfig(
                side="red",
                units=[
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_500.0, 5_000.0]),
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[3_500.0, 5_080.0]),
                    # Distant reserve keeps the session running through post-combat medical care
                    InitialUnitConfig(unit_type="us_m2a3_bradley", count=1, position=[28_000.0, 18_000.0]),
                ],
                depots=[
                    DepotConfig(
                        depot_id="red_med_depot",
                        position=[28_000.0, 18_000.0, 0.0],
                        depot_type=DepotType.SUPPLY_POINT.name,
                        capacity_tons=100.0,
                        throughput_tons_per_hour=20.0,
                        condition=1.0,
                        initial_inventory=red_depot_items,
                    ),
                ],
                experience_level=0.85,
                morale_initial="STEADY",
            ),
        ],
        calibration_overrides=CalibrationSchema(
            destruction_threshold=0.98,
            disable_threshold=0.95,
            morale_degrade_rate_modifier=0.0,
            enable_event_feedback=True,
        ),
        logistics=LogisticsConfig(
            enabled=True,
            update_interval_seconds=3600.0,
            unit_profiles=[
                _squad_profile("blue", "us_m2a3_bradley"),
                _squad_profile("red", "us_m2a3_bradley"),
            ],
            medical=MedicalLogisticsConfig(
                enabled=medical_enabled,
                triage_policy=triage_policy,
                facilities=facilities,
                evacuation_assets=assets,
                evacuation_routes=routes,
                class_viii_consumption=ClassVIIIConsumptionProfileConfig(),
                rtd_probability_minor=rtd_minor,
                rtd_probability_serious=rtd_serious,
                rtd_probability_critical=rtd_critical,
                prehospital_dow_rate_serious_per_hour=prehospital_dow_serious,
                prehospital_dow_rate_critical_per_hour=prehospital_dow_critical,
                triage_time_hours=0.05,
            ),
        ),
    )


def _run_session(
    config: CampaignScenarioConfig,
    *,
    seed: int = 42,
    ticks: int = 240,
) -> Any:
    factory = SimulationRuntimeFactory()
    prepared = factory.prepare_config(
        config,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id="medical-test"),),
    )
    session = prepared.build(
        "medical-test",
        seed=seed,
        max_ticks=ticks,
        record_events=True,
        campaign_config=CampaignConfig(
            enable_strategic_movement=False,
            enable_maintenance=False,
        ),
        strict_mode=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    for _ in range(ticks):
        if session.step():
            break
    return session


def _blue_personnel_summary(ctx: Any) -> dict[str, int]:
    members = [m for u in ctx.units_by_side["blue"] for m in u.personnel]
    return {
        "total": len(members),
        "healthy": sum(1 for m in members if m.injury is InjuryState.HEALTHY),
        "minor": sum(1 for m in members if m.injury is InjuryState.MINOR_WOUND),
        "serious": sum(1 for m in members if m.injury is InjuryState.SERIOUS_WOUND),
        "critical": sum(1 for m in members if m.injury is InjuryState.CRITICAL),
        "kia": sum(1 for m in members if m.injury is InjuryState.KIA),
        "effective": PersonnelManager.effective_count(members),
    }


def _depot_class_viii_snapshot(ctx: Any, depot_id: str = "blue_med_depot") -> dict[str, float]:
    sp = ctx.stockpile_manager
    return {
        item: sp.get_depot_class_viii_available(depot_id, item)
        for item in ("medical_kit_basic", "blood_unit", "surgical_supplies")
    }


class TestMedicalEnabledVsDisabledControls:
    def test_enabled_vs_disabled_medical_production_controls(self) -> None:
        cfg_enabled = _make_medical_battle_config(medical_enabled=True)
        cfg_disabled = _make_medical_battle_config(medical_enabled=False)

        sess_on = _run_session(cfg_enabled, seed=42, ticks=220)
        sess_off = _run_session(cfg_disabled, seed=42, ticks=220)

        # Disabled control: zero runtime facilities, zero admissions, zero Class VIII spent, zero medical events
        assert sess_off.context.medical_engine.runtime_owned is False
        assert sess_off.context.medical_engine.list_facilities() == []
        assert sess_off.context.medical_engine.all_casualties() == []
        assert _depot_class_viii_snapshot(sess_off.context) == {
            "medical_kit_basic": 100.0,
            "blood_unit": 100.0,
            "surgical_supplies": 50.0,
        }
        off_med_events = [
            e
            for e in sess_off.recorder.events
            if e.event_type
            in {
                "CasualtyEvacuatedEvent",
                "CasualtyAdmittedEvent",
                "CasualtyTreatedEvent",
                "ReturnToDutyEvent",
                "CasualtyDiedOfWoundsEvent",
            }
        ]
        assert off_med_events == []

        # Enabled control: loaded Role 1 + Role 2 topology, real combat wounded admitted,
        # real Class VIII consumed from StockpileManager depot, treatments & RTD completed
        med_on = sess_on.context.medical_engine
        assert med_on.runtime_owned is True
        assert [f.facility_id for f in med_on.list_facilities()] == ["blue_aid_1", "blue_csh_1"]
        casualties = [c for c in med_on.all_casualties() if c.side == "blue"]
        assert len(casualties) >= 4, "production battle must admit Blue wounded casualties automatically"

        stock_after = _depot_class_viii_snapshot(sess_on.context)
        assert stock_after["medical_kit_basic"] < 100.0
        assert stock_after["blood_unit"] < 100.0
        assert stock_after["surgical_supplies"] < 50.0

        event_types = {e.event_type for e in sess_on.recorder.events}
        assert "PersonnelCasualtyEvent" in event_types
        assert "CasualtyEvacuatedEvent" in event_types
        assert "CasualtyAdmittedEvent" in event_types
        assert "CasualtyTreatedEvent" in event_types
        assert "ReturnToDutyEvent" in event_types
        assert any(c.outcome == "RTD" for c in casualties)


class TestMedicalResourceCapacityAndGoldenHourControls:
    def test_stocked_vs_depleted_class_viii_changes_consumption_rtd_dow_and_unit_strength(self) -> None:
        cfg_stocked = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=True,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.9,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
            duration_hours=36.0,
        )
        cfg_depleted = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=False,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.9,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
            duration_hours=36.0,
        )

        sess_stocked = _run_session(cfg_stocked, seed=42, ticks=350)
        sess_depleted = _run_session(cfg_depleted, seed=42, ticks=350)

        # Stocked depot actually consumes real Class VIII; depleted starts & stays at 0
        stocked_rem = _depot_class_viii_snapshot(sess_stocked.context)
        depleted_rem = _depot_class_viii_snapshot(sess_depleted.context)
        assert stocked_rem["medical_kit_basic"] < 100.0
        assert stocked_rem["blood_unit"] < 100.0
        assert stocked_rem["surgical_supplies"] < 50.0
        assert depleted_rem == {
            "medical_kit_basic": 0.0,
            "blood_unit": 0.0,
            "surgical_supplies": 0.0,
        }

        stocked_cas = [c for c in sess_stocked.context.medical_engine.all_casualties() if c.side == "blue"]
        depleted_cas = [c for c in sess_depleted.context.medical_engine.all_casualties() if c.side == "blue"]
        assert len(stocked_cas) >= 4
        assert len(depleted_cas) >= 4

        stocked_rtd = sum(1 for c in stocked_cas if c.outcome == "RTD")
        depleted_rtd = sum(1 for c in depleted_cas if c.outcome == "RTD")
        stocked_dow = sum(1 for c in stocked_cas if c.outcome == "DIED_OF_WOUNDS")
        depleted_dow = sum(1 for c in depleted_cas if c.outcome == "DIED_OF_WOUNDS")

        assert stocked_rtd > depleted_rtd
        assert depleted_rtd == 0
        assert depleted_dow > stocked_dow

        # Observable unit/crew strength outcome difference!
        stocked_strength = _blue_personnel_summary(sess_stocked.context)
        depleted_strength = _blue_personnel_summary(sess_depleted.context)
        assert stocked_strength["effective"] > depleted_strength["effective"]
        assert stocked_strength["healthy"] > depleted_strength["healthy"]
        assert depleted_strength["kia"] > stocked_strength["kia"]

        # Depleted control emits explicit Class VIII shortage and DOW events
        depleted_ev_types = {e.event_type for e in sess_depleted.recorder.events}
        assert "MedicalSupplyShortageEvent" in depleted_ev_types
        assert "CasualtyDiedOfWoundsEvent" in depleted_ev_types
        assert "ReturnToDutyEvent" not in depleted_ev_types

    def test_ample_vs_overwhelmed_capacity_and_staff_changes_outcomes(self) -> None:
        cfg_ample = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=True,
            include_field_hospital=False,
            aid_capacity=20,
            aid_staff=10,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.95,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
        )
        cfg_overwhelmed = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=True,
            include_field_hospital=False,
            aid_capacity=1,
            aid_staff=1,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.95,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
        )

        sess_ample = _run_session(cfg_ample, seed=42, ticks=80)
        sess_over = _run_session(cfg_overwhelmed, seed=42, ticks=80)

        over_events = {e.event_type for e in sess_over.recorder.events}
        ample_events = {e.event_type for e in sess_ample.recorder.events}
        assert "MedicalCapacityOverflowEvent" in over_events
        assert "MedicalCapacityOverflowEvent" not in ample_events

        ample_blue = [c for c in sess_ample.context.medical_engine.all_casualties() if c.side == "blue"]
        over_blue = [c for c in sess_over.context.medical_engine.all_casualties() if c.side == "blue"]
        ample_rtd = sum(1 for c in ample_blue if c.outcome == "RTD")
        over_rtd = sum(1 for c in over_blue if c.outcome == "RTD")
        ample_dow = sum(1 for c in ample_blue if c.outcome == "DIED_OF_WOUNDS")
        over_dow = sum(1 for c in over_blue if c.outcome == "DIED_OF_WOUNDS")
        assert ample_rtd > over_rtd
        assert over_dow > ample_dow

        ample_strength = _blue_personnel_summary(sess_ample.context)
        over_strength = _blue_personnel_summary(sess_over.context)
        assert ample_strength["healthy"] > over_strength["healthy"]
        assert over_strength["kia"] > ample_strength["kia"]

    def test_air_medevac_vs_slow_litter_golden_hour_mortality_control(self) -> None:
        cfg_air = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=True,
            evac_mode="AIR_MEDEVAC",
            evac_speed_mps=65.0,
            evac_loading_delay_s=60.0,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.95,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
        )
        cfg_slow = _make_medical_battle_config(
            medical_enabled=True,
            stocked_class_viii=True,
            evac_mode="LITTER_CARRY",
            evac_speed_mps=0.25,
            evac_loading_delay_s=600.0,
            route_condition=0.5,
            rtd_minor=1.0,
            rtd_serious=1.0,
            rtd_critical=0.95,
            prehospital_dow_serious=0.45,
            prehospital_dow_critical=1.20,
        )

        sess_air = _run_session(cfg_air, seed=42, ticks=260)
        sess_slow = _run_session(cfg_slow, seed=42, ticks=260)

        air_blue = [c for c in sess_air.context.medical_engine.all_casualties() if c.side == "blue"]
        slow_blue = [c for c in sess_slow.context.medical_engine.all_casualties() if c.side == "blue"]
        air_dow = sum(1 for c in air_blue if c.outcome == "DIED_OF_WOUNDS")
        slow_dow = sum(1 for c in slow_blue if c.outcome == "DIED_OF_WOUNDS")
        assert slow_dow > air_dow

        # AIR_MEDEVAC gets serious/critical casualties into surgical care -> consumes blood/surgical supplies
        air_stock = _depot_class_viii_snapshot(sess_air.context)
        slow_stock = _depot_class_viii_snapshot(sess_slow.context)
        assert air_stock["blood_unit"] < slow_stock["blood_unit"]
        assert air_stock["surgical_supplies"] < slow_stock["surgical_supplies"]
        assert _blue_personnel_summary(sess_slow.context)["kia"] > _blue_personnel_summary(sess_air.context)["kia"]

    def test_single_commit_personnel_conservation_and_no_double_counting(self) -> None:
        cfg = _make_medical_battle_config(medical_enabled=True, stocked_class_viii=True)
        factory = SimulationRuntimeFactory()
        prepared = factory.prepare_config(
            cfg,
            DATA_DIR,
            variants=(AnalysisVariant(variant_id="conservation"),),
        )
        session = prepared.build(
            "conservation",
            seed=42,
            max_ticks=150,
            record_events=True,
            campaign_config=CampaignConfig(
                enable_strategic_movement=False,
                enable_maintenance=False,
            ),
            strict_mode=True,
        )
        assert session.recorder is not None
        session.recorder.start()
        ctx = session.context
        med = ctx.medical_engine
        initial_total = sum(len(u.personnel) for u in ctx.units_by_side["blue"])

        for _ in range(120):
            session.step()
            # Every single tick: verify zero double-counting between Unit.personnel and MedicalEngine
            all_blue_members = {
                (u.entity_id, m.member_id): m
                for u in ctx.units_by_side["blue"]
                for m in u.personnel
            }
            assert len(all_blue_members) == initial_total
            for rec in med.all_casualties():
                if rec.side != "blue":
                    continue
                member = all_blue_members[(rec.unit_id, rec.member_id)]
                if rec.outcome is None:
                    assert int(member.injury) == rec.severity
                    assert member.injury is not InjuryState.KIA
                elif rec.outcome == "DIED_OF_WOUNDS":
                    assert member.injury is InjuryState.KIA
                elif rec.outcome == "RTD":
                    unit = next(u for u in ctx.units_by_side["blue"] if u.entity_id == rec.unit_id)
                    if unit.status != UnitStatus.DESTROYED:
                        assert member.is_effective()

            # Facility patient counts & evacuation asset in-transit counts conserve strictly
            for fac in med.list_facilities():
                admitted = sum(
                    1
                    for rec in med.all_casualties()
                    if rec.outcome is None
                    and rec.facility_id == fac.facility_id
                    and rec.status in ("AWAITING_TRIAGE", "AWAITING_TREATMENT", "AWAITING_SUPPLIES", "IN_TREATMENT")
                )
                assert fac.current_patients == admitted
                assert fac.current_patients <= fac.capacity
            for asset in med.list_evacuation_assets():
                in_transit = sum(
                    1
                    for rec in med.all_casualties()
                    if rec.outcome is None
                    and rec.status == "EVACUATING"
                    and rec.evacuation_asset_id == asset.asset_id
                )
                assert asset.in_transit_patients == in_transit
                assert asset.in_transit_patients <= asset.patient_capacity


class TestMedicalPreflightAndDeterminism:
    def test_preflight_rejects_invalid_medical_topology_before_rng(self) -> None:
        loader = ScenarioLoader(DATA_DIR)

        # 1. Misplaced root 'medical' key rejected
        base_dict = _make_medical_battle_config(medical_enabled=False).model_dump(mode="json")
        with pytest.raises(ValueError, match="unknown scenario root field"):
            parse_campaign_scenario_config({**base_dict, "medical": {"enabled": True}})
        with pytest.raises(ValueError, match="Misplaced scenario medical"):
            CampaignScenarioConfig.model_validate({**base_dict, "medical": {"enabled": True}})

        # 2. Unknown Class VIII catalog item rejected pre-runtime
        bad_item_cfg = _make_medical_battle_config(medical_enabled=True)
        bad_med = bad_item_cfg.logistics.medical.model_copy(
            update={
                "class_viii_consumption": ClassVIIIConsumptionProfileConfig(
                    minor={"not_a_real_class_viii_item": 1.0},
                ),
            },
        )
        bad_item_cfg = bad_item_cfg.model_copy(
            update={"logistics": bad_item_cfg.logistics.model_copy(update={"medical": bad_med})},
        )
        with pytest.raises(ScenarioReferenceError, match="unknown supply item"):
            loader.load(Path("inline.yaml"), seed=42, scenario_config=bad_item_cfg)

        # 3. Non-Class-VIII catalog item (fuel_diesel) rejected pre-runtime
        wrong_class_med = bad_item_cfg.logistics.medical.model_copy(
            update={
                "class_viii_consumption": ClassVIIIConsumptionProfileConfig(
                    minor={"fuel_diesel": 1.0},
                ),
            },
        )
        wrong_class_cfg = bad_item_cfg.model_copy(
            update={"logistics": bad_item_cfg.logistics.model_copy(update={"medical": wrong_class_med})},
        )
        with pytest.raises(ScenarioReferenceError, match="expected CLASS_VIII"):
            loader.load(Path("inline.yaml"), seed=42, scenario_config=wrong_class_cfg)

        # 4. AIR_MEDEVAC rejected in pre-helicopter era (ww2)
        ww2_cfg = _make_medical_battle_config(
            medical_enabled=True,
            evac_mode="AIR_MEDEVAC",
            era="ww2",
        )
        with pytest.raises(ScenarioReferenceError, match="forbids AIR_MEDEVAC"):
            loader.load(Path("inline.yaml"), seed=42, scenario_config=ww2_cfg)

        # 5. Cross-side supply depot rejected at schema boundary
        with pytest.raises(ValueError, match="belongs to side"):
            bad_depot_fac = MedicalFacilityConfig(
                facility_id="bad_f",
                side="blue",
                facility_type="AID_STATION",
                position=[1000.0, 1000.0],
                staff_count=2,
                supply_depot_id="red_med_depot",
            )
            bad_dict = _make_medical_battle_config(medical_enabled=True).model_dump(mode="json")
            bad_dict["logistics"]["medical"]["facilities"][0] = bad_depot_fac.model_dump(mode="json")
            bad_dict["logistics"]["medical"]["evacuation_routes"][0]["to_facility_id"] = "bad_f"
            bad_dict["logistics"]["medical"]["evacuation_routes"][1]["from_facility_id"] = "bad_f"
            CampaignScenarioConfig.model_validate(bad_dict)

    def test_deterministic_replay_and_logistics_rng_authority(self) -> None:
        cfg = _make_medical_battle_config(medical_enabled=True, stocked_class_viii=True)
        sess1 = _run_session(cfg, seed=125, ticks=160)
        sess2 = _run_session(cfg, seed=125, ticks=160)

        assert sess1.engine.checkpoint() == sess2.engine.checkpoint()
        assert sess1.context.medical_engine.get_state() == sess2.context.medical_engine.get_state()
        assert _depot_class_viii_snapshot(sess1.context) == _depot_class_viii_snapshot(sess2.context)
        assert _blue_personnel_summary(sess1.context) == _blue_personnel_summary(sess2.context)
        assert (
            sess1.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]
            == sess2.context.rng_manager.get_state()["streams"][ModuleId.LOGISTICS.value]
        )


@pytest.mark.asyncio
async def test_fastapi_exposes_automatic_medical_lifecycle_events() -> None:
    """Real FastAPI /api/runs/from-config + /api/runs/{id}/events exposes medical lifecycle."""
    settings = ApiSettings(db_path=":memory:", data_dir=str(DATA_DIR))
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    cfg = _make_medical_battle_config(
        medical_enabled=True,
        stocked_class_viii=True,
        rtd_minor=1.0,
        rtd_serious=1.0,
        duration_hours=16.0,
    )
    raw_cfg = cfg.model_dump(mode="json")

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            val_ok = await client.post("/api/scenarios/validate", json={"config": raw_cfg})
            assert val_ok.status_code == 200
            assert val_ok.json() == {"valid": True, "errors": []}

            resp = await client.post(
                "/api/runs/from-config",
                json={"config": raw_cfg, "seed": 42, "max_ticks": 160},
            )
            assert resp.status_code == 202, resp.text
            run_id = resp.json()["run_id"]

            detail: dict[str, Any] | None = None
            for _ in range(300):
                detail_resp = await client.get(f"/api/runs/{run_id}")
                assert detail_resp.status_code == 200
                detail = detail_resp.json()
                if detail["status"] in {"completed", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.05)

            assert detail is not None
            assert detail["status"] == "completed", detail.get("error_message")

            ev_resp = await client.get(f"/api/runs/{run_id}/events", params={"limit": 500})
            assert ev_resp.status_code == 200
            events = ev_resp.json()["events"]
            event_types = {e["event_type"] for e in events}
            assert "CasualtyEvacuatedEvent" in event_types
            assert "CasualtyAdmittedEvent" in event_types
            assert "CasualtyTreatedEvent" in event_types
            assert "ReturnToDutyEvent" in event_types
