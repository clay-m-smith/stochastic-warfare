"""v119 TYPED_ATOMIC checkpoint continuation, tamper/split-brain, and aggregation tests for Phase 125 / REM-038."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.entities.personnel import InjuryState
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
from stochastic_warfare.simulation.aggregation_state import unsupported_aggregation_owner_names
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.context_checkpoint import (
    CheckpointOwnerDisposition,
    _checkpoint_owner_disposition,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.force_builder import InitialUnitConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    DepotConfig,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
VARIANT_ID = "medical-checkpoint-default"


def _make_checkpoint_config() -> CampaignScenarioConfig:
    profile_blue_ifv = UnitLogisticsProfileConfig(
        side="blue",
        unit_type="us_m2a3_bradley",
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
    profile_red = profile_blue_ifv.model_copy(update={"side": "red", "unit_type": "us_m2a3_bradley"})
    return CampaignScenarioConfig(
        name="Phase 125 Medical Checkpoint Continuation",
        date="2024-06-15T12:00:00Z",
        duration_hours=24.0,
        latitude=32.0,
        longitude=44.0,
        era="modern",
        tick_duration_seconds=300.0,
        tick_resolution=TickResolutionConfig(strategic_s=300.0, operational_s=300.0, tactical_s=300.0),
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
                        initial_inventory=[
                            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="medical_kit_basic", quantity=100.0),
                            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="blood_unit", quantity=100.0),
                            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="surgical_supplies", quantity=50.0),
                        ],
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
                        initial_inventory=[
                            SupplyQuantityConfig(supply_class="CLASS_VIII", item_id="medical_kit_basic", quantity=50.0),
                        ],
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
            unit_profiles=[profile_blue_ifv, profile_red],
            medical=MedicalLogisticsConfig(
                enabled=True,
                facilities=[
                    MedicalFacilityConfig(
                        facility_id="blue_aid_1",
                        side="blue",
                        facility_type="AID_STATION",
                        position=[2_000.0, 5_000.0, 0.0],
                        capacity=12,
                        staff_count=6,
                        supply_depot_id="blue_med_depot",
                    ),
                    MedicalFacilityConfig(
                        facility_id="blue_csh_1",
                        side="blue",
                        facility_type="FIELD_HOSPITAL",
                        position=[1_000.0, 5_000.0, 0.0],
                        capacity=24,
                        staff_count=10,
                        supply_depot_id="blue_med_depot",
                    ),
                ],
                evacuation_assets=[
                    EvacuationAssetConfig(
                        asset_id="blue_evac_1",
                        side="blue",
                        mode="GROUND_AMBULANCE",
                        speed_mps=15.0,
                        patient_capacity=8,
                        loading_delay_seconds=120.0,
                    ),
                ],
                evacuation_routes=[
                    EvacuationRouteConfig(
                        route_id="blue_poi_to_aid",
                        side="blue",
                        asset_id="blue_evac_1",
                        to_facility_id="blue_aid_1",
                        unit_types=["us_m2a3_bradley"],
                    ),
                    EvacuationRouteConfig(
                        route_id="blue_aid_to_csh",
                        side="blue",
                        asset_id="blue_evac_1",
                        from_facility_id="blue_aid_1",
                        to_facility_id="blue_csh_1",
                    ),
                ],
                class_viii_consumption=ClassVIIIConsumptionProfileConfig(),
                rtd_probability_minor=0.95,
                rtd_probability_serious=0.85,
                rtd_probability_critical=0.60,
                triage_time_hours=0.05,
            ),
        ),
    )


def _prepare() -> PreparedScenario:
    factory = SimulationRuntimeFactory()
    return factory.prepare_config(
        _make_checkpoint_config(),
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=VARIANT_ID),),
    )


def _build(prepared: PreparedScenario, seed: int = 42, max_ticks: int = 280) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        campaign_config=CampaignConfig(
            enable_strategic_movement=False,
            enable_maintenance=False,
        ),
        strict_mode=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    return session


def _advance_until_active_medical_care(session: RuntimeSession, max_ticks: int = 100) -> int:
    """Advance until at least one casualty is actively IN_TREATMENT."""
    med = session.context.medical_engine
    for tick in range(1, max_ticks + 1):
        session.step()
        if any(c.outcome is None and c.status == "IN_TREATMENT" for c in med.all_casualties()):
            return tick
    pytest.fail("Did not reach active IN_TREATMENT medical state within max_ticks")


def test_checkpoint_version_and_typed_atomic_disposition() -> None:
    assert _CHECKPOINT_VERSION == 119
    assert _checkpoint_owner_disposition("medical_engine") is CheckpointOwnerDisposition.TYPED_ATOMIC


def test_v119_fresh_and_inplace_medical_continuation_byte_identical() -> None:
    prepared = _prepare()
    control = _build(prepared, seed=42)
    _advance_until_active_medical_care(control)

    checkpoint_at_t = control.engine.checkpoint()
    parsed_at_t = json.loads(checkpoint_at_t.decode("utf-8"))
    assert parsed_at_t["checkpoint_version"] == 119
    assert parsed_at_t["context"]["medical_engine"]["schema_version"] == 2
    assert parsed_at_t["context"]["medical_engine"]["runtime_owned"] is True

    # Advance uninterrupted control through treatment completions & RTD/DOW
    for _ in range(160):
        control.step()
    uninterrupted_final = control.engine.checkpoint()
    assert any(
        c.outcome is not None
        for c in control.context.medical_engine.all_casualties()
    )

    # 1. In-place restore & continuation
    control.engine.restore(checkpoint_at_t)
    assert control.engine.checkpoint() == checkpoint_at_t
    for _ in range(160):
        control.step()
    assert control.engine.checkpoint() == uninterrupted_final

    # 2. Fresh-session restore & continuation
    fresh = _build(prepared, seed=42)
    fresh.engine.restore(checkpoint_at_t)
    assert fresh.engine.checkpoint() == checkpoint_at_t
    for _ in range(160):
        fresh.step()
    assert fresh.engine.checkpoint() == uninterrupted_final


def test_cross_process_pythonhashseed_checkpoint_byte_invariance() -> None:
    script = (
        "import hashlib\n"
        "from tests.integration.checkpoint.test_medical_continuation import _prepare, _build, _advance_until_active_medical_care\n"
        "prepared = _prepare()\n"
        "sess = _build(prepared, seed=42)\n"
        "_advance_until_active_medical_care(sess)\n"
        "for _ in range(25):\n"
        "    sess.step()\n"
        "raw = sess.engine.checkpoint()\n"
        "print(len(raw), hashlib.sha256(raw).hexdigest())\n"
    )
    outputs = []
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


def _mutate_medical_payload(base_state: dict[str, Any], case_name: str) -> dict[str, Any]:
    tampered = copy.deepcopy(base_state)
    ctx_state = tampered["context"]
    med = ctx_state["medical_engine"]
    active_mids = sorted(
        mid for mid, rec in med["casualties"].items() if rec["outcome"] is None
    )
    in_tx_keys = sorted(
        key
        for key, rec in med["casualties"].items()
        if rec["outcome"] is None and rec["status"] == "IN_TREATMENT"
    )
    assert active_mids and in_tx_keys
    target_key = in_tx_keys[0]
    target_rec = med["casualties"][target_key]
    target_mid = target_rec["member_id"]

    if case_name == "missing_medical_key":
        del ctx_state["medical_engine"]
    elif case_name == "wrong_schema_version":
        med["schema_version"] = 99
    elif case_name == "runtime_owned_false":
        med["runtime_owned"] = False
    elif case_name == "configuration_fingerprint_tamper":
        med["configuration_fingerprint"] = "0" * 64
    elif case_name == "sim_time_clock_mismatch":
        med["sim_time"] = med["sim_time"] + 5.0
    elif case_name == "unknown_facility_id":
        med["facilities"]["ghost_aid"] = copy.deepcopy(next(iter(med["facilities"].values())))
        med["facilities"]["ghost_aid"]["facility_id"] = "ghost_aid"
    elif case_name == "facility_occupancy_mismatch":
        fid = target_rec["facility_id"]
        med["facilities"][fid]["current_patients"] = 0
    elif case_name == "facility_capacity_exceeded":
        fid = target_rec["facility_id"]
        med["facilities"][fid]["current_patients"] = med["facilities"][fid]["capacity"] + 1
    elif case_name == "in_transit_mismatch":
        aid = next(iter(med["evacuation_assets"]))
        med["evacuation_assets"][aid]["in_transit_patients"] = (
            med["evacuation_assets"][aid]["in_transit_patients"] + 1
        )
    elif case_name == "split_brain_active_patient_healthy":
        # Unit.personnel says HEALTHY while MedicalEngine says IN_TREATMENT!
        uid = target_rec["unit_id"]
        for u_dict in ctx_state["units_by_side"]["blue"]:
            if u_dict["entity_id"] == uid:
                for p in u_dict["personnel"]:
                    if p["member_id"] == target_mid:
                        p["injury"] = int(InjuryState.HEALTHY)
    elif case_name == "split_brain_dow_not_kia":
        target_rec["status"] = "DIED_OF_WOUNDS"
        target_rec["outcome"] = "DIED_OF_WOUNDS"
        fid = target_rec["facility_id"]
        med["facilities"][fid]["current_patients"] = max(
            0, med["facilities"][fid]["current_patients"] - 1
        )
        # Unit.personnel still wounded (not KIA)!
    elif case_name == "split_brain_rtd_still_critical":
        target_rec["status"] = "TREATED"
        target_rec["outcome"] = "RTD"
        fid = target_rec["facility_id"]
        med["facilities"][fid]["current_patients"] = max(
            0, med["facilities"][fid]["current_patients"] - 1
        )
        uid = target_rec["unit_id"]
        for u_dict in ctx_state["units_by_side"]["blue"]:
            if u_dict["entity_id"] == uid:
                for p in u_dict["personnel"]:
                    if p["member_id"] == target_mid:
                        p["injury"] = int(InjuryState.CRITICAL)
    elif case_name == "missing_class_viii_consumed_in_treatment":
        target_rec["class_viii_consumed"] = {}
    elif case_name == "non_class_viii_item_consumed":
        target_rec["class_viii_consumed"] = {"fuel_diesel": 1.0}
    elif case_name == "chronology_treatment_before_admission":
        target_rec["treatment_start"] = max(0.0, (target_rec["admission_time"] or 0.1) - 0.05)
        if target_rec["admission_time"] == 0.0:
            target_rec["admission_time"] = 0.05
            target_rec["treatment_start"] = 0.0
    elif case_name == "chronology_completion_before_start":
        target_rec["estimated_completion"] = max(0.0, target_rec["treatment_start"] - 0.01)
    else:
        raise AssertionError(f"Unknown tamper case: {case_name}")
    return tampered


@pytest.mark.parametrize(
    "case_name",
    [
        "missing_medical_key",
        "wrong_schema_version",
        "runtime_owned_false",
        "configuration_fingerprint_tamper",
        "sim_time_clock_mismatch",
        "unknown_facility_id",
        "facility_occupancy_mismatch",
        "facility_capacity_exceeded",
        "in_transit_mismatch",
        "split_brain_active_patient_healthy",
        "split_brain_dow_not_kia",
        "split_brain_rtd_still_critical",
        "missing_class_viii_consumed_in_treatment",
        "non_class_viii_item_consumed",
        "chronology_treatment_before_admission",
        "chronology_completion_before_start",
    ],
)
def test_v119_medical_tamper_and_split_brain_fail_closed_atomically(case_name: str) -> None:
    prepared = _prepare()
    session = _build(prepared, seed=42)
    _advance_until_active_medical_care(session)

    valid_bytes = session.engine.checkpoint()
    valid_state = json.loads(valid_bytes.decode("utf-8"))

    # Advance 5 more ticks so live runtime differs from checkpoint_at_t
    for _ in range(5):
        session.step()
    live_before = session.engine.checkpoint()
    assert live_before != valid_bytes

    tampered_state = _mutate_medical_payload(valid_state, case_name)
    tampered_bytes = json.dumps(tampered_state, sort_keys=True).encode("utf-8")

    with pytest.raises(ValueError):
        session.engine.restore(tampered_bytes)

    # Atomic rollback invariant: live runtime bytes are 100% unchanged!
    assert session.engine.checkpoint() == live_before


def test_aggregation_fails_closed_for_runtime_owned_medical_engine() -> None:
    prepared = _prepare()
    session = _build(prepared, seed=42)
    ctx = session.context
    unsupported = unsupported_aggregation_owner_names(ctx)
    assert "medical_engine" in unsupported
