"""Production-path active deception checkpoint & FOW integrity tests (Phase 133 / REM-046)."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from stochastic_warfare.c2.ai.ooda import OODAPhase
from stochastic_warfare.c2.communications import CommEquipmentLoader
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.detection.deception import (
    DeceptionEngine,
    DeceptionType,
)
from stochastic_warfare.detection.fog_of_war import DataLinkConfig
from stochastic_warfare.detection.signatures import (
    AcousticSignature,
    EMSignature,
    RadarSignature,
    SignatureProfile,
    ThermalSignature,
    VisualSignature,
)
from stochastic_warfare.entities.organization.echelons import EchelonLevel
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import CampaignScenarioConfig
from tests.conftest import make_versionless_legacy_morale_checkpoint

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PROJECT_ROOT / "data"
VARIANT_ID = "phase133-deception-checkpoint"


def _deception_scenario_config(
    *,
    name: str = "phase133_deception_probe",
    enable_fog_of_war: bool = True,
    enable_c2_friction: bool = True,
    deception_phantom_count: int = 3,
    tick_duration_s: int = 10,
) -> CampaignScenarioConfig:
    """Build a minimal real-catalog modern FOW+C2 scenario for deception proofs."""
    return CampaignScenarioConfig.model_validate(
        {
            "name": name,
            "date": "2025-06-01T12:00:00Z",
            "duration_hours": 1.0,
            "era": "modern",
            "tick_resolution": {
                "strategic_s": 3600,
                "operational_s": 300,
                "tactical_s": tick_duration_s,
            },
            "weather_conditions": {
                "visibility_m": 25_000.0,
                "wind_speed_mps": 2.0,
                "wind_direction_deg": 0.0,
                "temperature_c": 15.0,
                "precipitation": "none",
                "cloud_cover": 0.0,
                "humidity": 0.5,
            },
            "terrain": {
                "width_m": 60_000,
                "height_m": 60_000,
                "cell_size_m": 1_000.0,
                "base_elevation_m": 0.0,
                "terrain_type": "open_field",
            },
            "sides": [
                {
                    "side": "blue",
                    "commander_profile": "balanced_default",
                    "units": [
                        {
                            "unit_type": "m1a2",
                            "count": 1,
                            "position": [2000.0, 2000.0, 0.0],
                        },
                        {
                            "unit_type": "m1a2",
                            "count": 1,
                            "position": [2050.0, 2000.0, 0.0],
                        },
                    ],
                },
                {
                    "side": "red",
                    "commander_profile": "balanced_default",
                    "units": [
                        {
                            "unit_type": "t72m",
                            "count": 1,
                            "position": [2000.0, 2800.0, 0.0],
                        },
                        {
                            "unit_type": "t72m",
                            "count": 1,
                            "position": [2050.0, 2800.0, 0.0],
                        },
                    ],
                },
            ],
            "commander_config": {
                "assignments": {
                    "blue_m1a2_0000": "balanced_default",
                    "red_t72m_0000": "balanced_default",
                },
            },
            "calibration_overrides": {
                "enable_fog_of_war": enable_fog_of_war,
                "enable_c2_friction": enable_c2_friction,
                "deception_phantom_count": deception_phantom_count,
                "defensive_sides": ["blue", "red"],
            },
        },
    )


def _prepare(
    config: CampaignScenarioConfig,
    *,
    variant_id: str = VARIANT_ID,
) -> PreparedScenario:
    factory = SimulationRuntimeFactory()
    return factory.prepare_config(
        config,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=variant_id),),
    )


def _configure_session(
    session: RuntimeSession,
    *,
    echelon_level: EchelonLevel = EchelonLevel.BATTALION,
    phase_timer_s: float = 5.0,
) -> None:
    """Disarm units, load real catalog comms, and configure OODA echelon via public state."""
    for attachments in session.context.unit_weapons.values():
        for attachment in attachments:
            for ammo_id in attachment.weapon.ammo_state.rounds_by_type:
                attachment.weapon.ammo_state.rounds_by_type[ammo_id] = 0
    for unit in session.context.units_by_side["blue"]:
        unit.heading = 0.0
    for unit in session.context.units_by_side["red"]:
        unit.heading = math.pi

    loader = CommEquipmentLoader(DATA_DIR / "comms")
    loader.load_all()
    comms = session.context.comms_engine
    assert comms is not None
    comms._loader = loader
    for unit in session.context.all_units():
        comms.register_unit(unit.entity_id, ["sincgars_vhf"])

    ooda = session.context.ooda_engine
    assert ooda is not None
    ooda_state = ooda.get_state()
    for cmd_state in ooda_state["commanders"].values():
        cmd_state["echelon_level"] = int(echelon_level)
        cmd_state["phase"] = int(OODAPhase.OBSERVE)
        cmd_state["phase_timer"] = float(phase_timer_s)
        cmd_state["phase_duration"] = float(phase_timer_s)
    ooda.set_state(ooda_state)


def _build_session(
    prepared: PreparedScenario,
    *,
    seed: int = 133_001,
    max_ticks: int = 240,
    echelon_level: EchelonLevel = EchelonLevel.BATTALION,
    phase_timer_s: float = 5.0,
) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=max_ticks,
        strict_mode=True,
        record_events=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    _configure_session(
        session,
        echelon_level=echelon_level,
        phase_timer_s=phase_timer_s,
    )
    return session


def _advance_to_stratagem_deception(
    session: RuntimeSession,
    *,
    max_steps: int = 150,
) -> int:
    """Step production engine until real OODA+planning+comms DECIDE deploys decoys."""
    for step_idx in range(1, max_steps + 1):
        assert session.step() is False
        if session.context.fog_of_war.get_active_decoys():
            return step_idx
        ooda = session.context.ooda_engine
        assert ooda is not None
        ooda_state = ooda.get_state()
        for cmd_state in ooda_state["commanders"].values():
            if cmd_state["phase_timer"] > 10.0:
                cmd_state["phase_timer"] = 5.0
                cmd_state["phase_duration"] = 5.0
        ooda.set_state(ooda_state)
    raise AssertionError("Production OODA stratagem did not deploy decoys within max_steps")


def _capture_full_owner_state(session: RuntimeSession) -> dict[str, Any]:
    """Capture complete mutable runtime state without mutating any owner."""
    ctx = session.context
    fog = ctx.fog_of_war
    assert fog is not None
    assert session.recorder is not None
    return {
        "clock": ctx.clock.get_state(),
        "rng": copy.deepcopy(ctx.rng_manager.get_state()),
        "world_views": {
            side: view.get_state()
            for side, view in sorted(fog._world_views.items())
        },
        "witnesses": fog.get_current_detection_witnesses(),
        "fusion": copy.deepcopy(fog.intel_fusion.get_state()),
        "deception": copy.deepcopy(fog._deception.get_state()),
        "targeting": copy.deepcopy(ctx.tactical_targeting.get_state()),
        "recorder": copy.deepcopy(session.recorder.get_state()),
        "detection_rng_id": id(ctx.rng_manager.get_stream(ModuleId.DETECTION)),
        "deception_rng_id": id(fog._deception._rng),
    }


def _recorded_events(
    session: RuntimeSession,
    event_type: str,
) -> list[dict[str, Any]]:
    assert session.recorder is not None
    return [
        ev.data
        for ev in session.recorder.events
        if ev.event_type == event_type
    ]


def _normalize_stratagem_uuids(checkpoint_bytes: bytes) -> dict[str, Any]:
    """Normalize only StratagemEngine's pre-existing uuid4 plan keys for exact cross-run comparison.

    Every other section (including fog_of_war, deception, rng, clock, units,
    battle, targeting, recorder, and victory) is compared strictly unmodified.
    """
    payload = json.loads(checkpoint_bytes)
    strat = payload["context"].get("stratagem_engine")
    if isinstance(strat, dict):
        active_plans = strat.get("active_plans", {})
        activation_ticks = strat.get("activation_ticks", {})
        normalized_plans = sorted(
            (
                {
                    **{k: v for k, v in plan.items() if k != "stratagem_id"},
                    "activation_tick": activation_ticks.get(sid),
                }
                for sid, plan in active_plans.items()
            ),
            key=lambda p: json.dumps(p, sort_keys=True),
        )
        payload["context"]["stratagem_engine"] = {
            "normalized_active_plans": normalized_plans,
        }
    return payload


@pytest.fixture(scope="module")
def primed_deception_fixture() -> tuple[PreparedScenario, bytes, dict[str, Any]]:
    """Prepare one real production deception checkpoint for the corruption matrix."""
    prepared = _prepare(_deception_scenario_config())
    source = _build_session(prepared, seed=133_300, max_ticks=240)
    _advance_to_stratagem_deception(source)
    valid_bytes = source.engine.checkpoint()
    return prepared, valid_bytes, json.loads(valid_bytes)


# ---------------------------------------------------------------------------
# 1. Production lifecycle, degradation, inactivation, assessment & controls
# ---------------------------------------------------------------------------


def test_production_deception_lifecycle_assessment_and_enabled_disabled_controls() -> None:
    """Prove production OODA deployment, degradation, inactivation, assessment effect, and controls."""
    prepared_on = _prepare(_deception_scenario_config())
    enabled = _build_session(prepared_on, seed=133_100, max_ticks=240)
    deploy_tick = _advance_to_stratagem_deception(enabled)

    fog_on = enabled.context.fog_of_war
    active_at_deploy = fog_on.get_active_decoys()
    assert len(active_at_deploy) >= 3
    assert fog_on._deception.decoy_counter == len(active_at_deploy)
    deploy_elapsed = float(enabled.context.clock.elapsed.total_seconds())
    assert deploy_elapsed > 0.0
    for idx, decoy in enumerate(active_at_deploy, start=1):
        assert decoy.decoy_id == f"decoy-{idx:04d}"
        assert decoy.deception_type is DeceptionType.FEINT
        assert decoy.active is True
        # Battle tick step 7c degrades active decoys by 0.01/s * 10s = 0.1 on the deploy tick
        assert decoy.deploy_time == pytest.approx(deploy_elapsed)
        assert decoy.effectiveness == pytest.approx(0.9)
        assert decoy.signature.profile_id == decoy.decoy_id
        assert decoy.signature.unit_type == "decoy"
        assert decoy.signature.visual.cross_section_m2 == 5.0
        assert decoy.signature.thermal.heat_output_kw == 200.0
        assert decoy.signature.radar.rcs_frontal_m2 == 10.0

    # StratagemActivatedEvent recorded on EventBus/Recorder
    deception_events = [
        ev
        for ev in _recorded_events(enabled, "StratagemActivatedEvent")
        if ev.get("stratagem_type") == "DECEPTION"
    ]
    assert len(deception_events) >= 1

    # Explicit unsupported scan-consumption boundary: normal FOW contacts retain ONLY roster units
    for side in ("blue", "red"):
        view = fog_on.get_world_view(side)
        assert len(view.contacts) > 0
        for contact_id in view.contacts:
            assert not contact_id.startswith("decoy-")
    for witness in fog_on.get_current_detection_witnesses():
        assert not witness.target_id.startswith("decoy-")

    # Trigger a fresh OBSERVE cycle while decoys are active so SituationAssessor observes inflated enemy_power
    ooda_state = enabled.context.ooda_engine.get_state()
    cmd_uid = "blue_m1a2_0001"
    ooda_state["commanders"][cmd_uid]["phase"] = int(OODAPhase.OBSERVE)
    ooda_state["commanders"][cmd_uid]["phase_timer"] = 5.0
    ooda_state["commanders"][cmd_uid]["phase_duration"] = 5.0
    enabled.context.ooda_engine.set_state(ooda_state)
    assess_events_before = len(_recorded_events(enabled, "SituationAssessedEvent"))
    assert enabled.step() is False
    assert len(_recorded_events(enabled, "SituationAssessedEvent")) > assess_events_before
    active_assessment = enabled.engine.battle_manager._cached_assessments[cmd_uid]
    # Real enemies = 2, active decoys >= 3 => enemy_power >= 5.0 => force_ratio <= 2/5 = 0.4
    assert active_assessment.force_ratio <= 2.0 / (2.0 + len(active_at_deploy)) + 1e-9

    # Step 10 ticks so initial decoys degrade to 0.0 and transition to inactive (retained)
    initial_ids = {d.decoy_id for d in active_at_deploy}
    for _ in range(10):
        assert enabled.step() is False
    by_id = {d.decoy_id: d for d in fog_on.get_all_decoys()}
    for did in initial_ids:
        assert by_id[did].active is False
        assert by_id[did].effectiveness == 0.0

    # --- Disabled Control 1: enable_fog_of_war=False ---
    prepared_no_fow = _prepare(
        _deception_scenario_config(
            name="phase133_no_fow",
            enable_fog_of_war=False,
        ),
    )
    no_fow = _build_session(prepared_no_fow, seed=133_100, max_ticks=240)
    for _ in range(deploy_tick + 2):
        assert no_fow.step() is False
        ooda_s = no_fow.context.ooda_engine.get_state()
        for cs in ooda_s["commanders"].values():
            if cs["phase_timer"] > 10.0:
                cs["phase_timer"] = 5.0
                cs["phase_duration"] = 5.0
        no_fow.context.ooda_engine.set_state(ooda_s)
    assert no_fow.context.fog_of_war.get_all_decoys() == []
    assert no_fow.context.fog_of_war._deception.decoy_counter == 0

    # --- Disabled Control 2: enable_c2_friction=False (with FOW enabled) ---
    prepared_no_c2 = _prepare(
        _deception_scenario_config(
            name="phase133_no_c2",
            enable_fog_of_war=True,
            enable_c2_friction=False,
        ),
    )
    no_c2 = _build_session(prepared_no_c2, seed=133_100, max_ticks=240)
    for _ in range(deploy_tick + 2):
        assert no_c2.step() is False
        ooda_s = no_c2.context.ooda_engine.get_state()
        for cs in ooda_s["commanders"].values():
            if cs["phase_timer"] > 10.0:
                cs["phase_timer"] = 5.0
                cs["phase_duration"] = 5.0
        no_c2.context.ooda_engine.set_state(ooda_s)
    assert no_c2.context.fog_of_war.get_all_decoys() == []
    assert no_c2.context.fog_of_war._deception.decoy_counter == 0

    # --- Disabled Control 3: deception_phantom_count=0 (stratagem activates, 0 decoys) ---
    prepared_zero = _prepare(
        _deception_scenario_config(
            name="phase133_zero_phantoms",
            enable_fog_of_war=True,
            enable_c2_friction=True,
            deception_phantom_count=0,
        ),
    )
    zero_phantoms = _build_session(prepared_zero, seed=133_100, max_ticks=240)
    for _ in range(deploy_tick):
        assert zero_phantoms.step() is False
        ooda_s = zero_phantoms.context.ooda_engine.get_state()
        for cs in ooda_s["commanders"].values():
            if cs["phase_timer"] > 10.0:
                cs["phase_timer"] = 5.0
                cs["phase_duration"] = 5.0
        zero_phantoms.context.ooda_engine.set_state(ooda_s)
    assert zero_phantoms.context.fog_of_war.get_all_decoys() == []
    assert zero_phantoms.context.fog_of_war._deception.decoy_counter == 0
    assert any(
        ev.get("stratagem_type") == "DECEPTION"
        for ev in _recorded_events(zero_phantoms, "StratagemActivatedEvent")
    )
    # Trigger OBSERVE on zero_phantoms and prove force_ratio is strictly higher without decoys
    ooda_z = zero_phantoms.context.ooda_engine.get_state()
    ooda_z["commanders"][cmd_uid]["phase"] = int(OODAPhase.OBSERVE)
    ooda_z["commanders"][cmd_uid]["phase_timer"] = 5.0
    ooda_z["commanders"][cmd_uid]["phase_duration"] = 5.0
    zero_phantoms.context.ooda_engine.set_state(ooda_z)
    assert zero_phantoms.step() is False
    zero_assessment = zero_phantoms.engine.battle_manager._cached_assessments[cmd_uid]
    assert zero_assessment.force_ratio > active_assessment.force_ratio

    # --- Disabled Control 4: below-echelon commander (COMPANY = 5 < BATTALION = 6) ---
    company_only = _build_session(
        prepared_on,
        seed=133_100,
        max_ticks=240,
        echelon_level=EchelonLevel.COMPANY,
    )
    for _ in range(deploy_tick + 2):
        assert company_only.step() is False
        ooda_s = company_only.context.ooda_engine.get_state()
        for cs in ooda_s["commanders"].values():
            if cs["phase_timer"] > 10.0:
                cs["phase_timer"] = 5.0
                cs["phase_duration"] = 5.0
        company_only.context.ooda_engine.set_state(ooda_s)
    assert company_only.context.fog_of_war.get_all_decoys() == []
    assert company_only.context.fog_of_war._deception.decoy_counter == 0


# ---------------------------------------------------------------------------
# 2. Exact fresh & in-place v119 checkpoint continuation + next-ID allocation
# ---------------------------------------------------------------------------


def test_production_v119_checkpoint_fresh_and_inplace_deception_continuation_exact() -> None:
    """Fresh and in-place v119 restore continue identically to uninterrupted control."""
    prepared = _prepare(_deception_scenario_config())
    control = _build_session(prepared, seed=133_200, max_ticks=240)
    _advance_to_stratagem_deception(control)

    fog = control.context.fog_of_war
    elapsed_now = float(control.context.clock.elapsed.total_seconds())
    # Add rich custom 5-domain SignatureProfile active decoy, soon-inactive decoy, and removed decoy
    custom_sig = SignatureProfile(
        profile_id="decoy-sam-emitter",
        unit_type="sa11_decoy",
        visual=VisualSignature(height_m=3.8, cross_section_m2=16.0, camouflage_factor=0.7),
        thermal=ThermalSignature(emissivity=0.93, heat_output_kw=480.0, contrast_modifier=1.25),
        radar=RadarSignature(rcs_frontal_m2=24.0, rcs_side_m2=42.0, rcs_rear_m2=18.0),
        acoustic=AcousticSignature(noise_db=82.0, speed_coefficient=1.8),
        electromagnetic=EMSignature(emitting=True, power_dbm=62.0, frequency_ghz=9.4),
    )
    custom_active = fog.deploy_decoy(
        Position(2600.0, 2300.0, 12.5),
        deception_type=DeceptionType.FALSE_EMISSIONS,
        effectiveness=0.35,
        signature=custom_sig,
        degradation_rate=0.02,
        deploy_time=elapsed_now,
    )
    will_expire = fog.deploy_decoy(
        Position(2700.0, 2400.0, 0.0),
        deception_type=DeceptionType.DECOY_THERMAL,
        effectiveness=0.05,
        degradation_rate=0.05,
        deploy_time=elapsed_now,
    )
    will_remove = fog.deploy_decoy(
        Position(2800.0, 2500.0, 0.0),
        deception_type=DeceptionType.DECOY_VISUAL,
        deploy_time=elapsed_now,
    )
    assert control.step() is False
    assert will_expire.active is False
    assert will_expire.effectiveness == 0.0
    assert custom_active.active is True
    assert custom_active.effectiveness == pytest.approx(0.15)
    fog.remove_decoy(will_remove.decoy_id)
    counter_at_checkpoint = fog._deception.decoy_counter
    assert counter_at_checkpoint > int(will_expire.decoy_id.split("-")[1])

    checkpoint = control.engine.checkpoint()
    parsed = json.loads(checkpoint)
    assert parsed["checkpoint_version"] == _CHECKPOINT_VERSION == 120
    dec_payload = parsed["context"]["fog_of_war"]["deception"]
    assert set(dec_payload) == {"decoys", "decoy_counter"}
    assert "rng_state" not in dec_payload
    assert dec_payload["decoy_counter"] == counter_at_checkpoint
    assert dec_payload["decoys"][custom_active.decoy_id]["signature"] == custom_sig.to_state()
    assert dec_payload["decoys"][will_expire.decoy_id]["active"] is False
    assert will_remove.decoy_id not in dec_payload["decoys"]

    # 1. Fresh runtime restore (different seed & distinct runtime objects)
    fresh = _build_session(prepared, seed=999_133, max_ticks=240)
    assert fresh.context.fog_of_war is not control.context.fog_of_war
    assert fresh.context.rng_manager is not control.context.rng_manager
    fresh.engine.restore(checkpoint)
    assert fresh.engine.checkpoint() == checkpoint
    assert fresh.context.fog_of_war._deception._rng is fresh.context.rng_manager.get_stream(ModuleId.DETECTION)
    fresh_custom = fresh.context.fog_of_war._deception._decoys[custom_active.decoy_id]
    assert fresh_custom.signature == custom_sig
    assert fresh_custom.position == Position(2600.0, 2300.0, 12.5)
    assert fresh_custom.deception_type is DeceptionType.FALSE_EMISSIONS

    # 2. In-place restore after advancing & mutating decoys/clock/RNG/FOW
    inplace = _build_session(prepared, seed=777_133, max_ticks=240)
    inplace.engine.restore(checkpoint)
    for _ in range(4):
        assert inplace.step() is False
    inplace.context.fog_of_war.deploy_decoy(Position(9999.0, 9999.0, 0.0))
    assert inplace.engine.checkpoint() != checkpoint
    inplace.engine.restore(checkpoint)
    assert inplace.engine.checkpoint() == checkpoint
    assert inplace.context.fog_of_war._deception._rng is inplace.context.rng_manager.get_stream(ModuleId.DETECTION)

    # 3. Continue all three branches through degradation, inactivation, OBSERVE assessment & events
    # First step verifies raw byte-exact continuation when no new random stratagem UUID is minted
    assert control.step() is False
    assert fresh.step() is False
    assert inplace.step() is False
    assert fresh.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    assert inplace.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    if (
        control.context.stratagem_engine.get_state()
        == fresh.context.stratagem_engine.get_state()
        == inplace.context.stratagem_engine.get_state()
    ):
        assert fresh.engine.checkpoint() == control.engine.checkpoint()
        assert inplace.engine.checkpoint() == control.engine.checkpoint()

    for _ in range(11):
        assert control.step() is False
        assert fresh.step() is False
        assert inplace.step() is False

    assert _normalize_stratagem_uuids(fresh.engine.checkpoint()) == _normalize_stratagem_uuids(
        control.engine.checkpoint(),
    )
    assert _normalize_stratagem_uuids(inplace.engine.checkpoint()) == _normalize_stratagem_uuids(
        control.engine.checkpoint(),
    )
    assert fresh.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    assert inplace.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    assert fresh.context.rng_manager.get_state() == control.context.rng_manager.get_state()
    assert inplace.context.rng_manager.get_state() == control.context.rng_manager.get_state()
    assert fresh.recorder.get_state()["events"] == control.recorder.get_state()["events"]
    assert inplace.recorder.get_state()["events"] == control.recorder.get_state()["events"]
    assert json.dumps(fresh.recorder.get_state(), sort_keys=True) == json.dumps(
        control.recorder.get_state(),
        sort_keys=True,
    )
    assert json.dumps(inplace.recorder.get_state(), sort_keys=True) == json.dumps(
        control.recorder.get_state(),
        sort_keys=True,
    )
    assert control.context.fog_of_war._deception._decoys[custom_active.decoy_id].active is False
    assert fresh.context.fog_of_war._deception._decoys[custom_active.decoy_id].active is False
    assert inplace.context.fog_of_war._deception._decoys[custom_active.decoy_id].active is False

    # Next-ID allocation continues monotonically identically on all three branches
    next_elapsed = float(control.context.clock.elapsed.total_seconds())
    n_ctrl = control.context.fog_of_war.deploy_decoy(Position(10.0, 20.0, 0.0), deploy_time=next_elapsed)
    n_fresh = fresh.context.fog_of_war.deploy_decoy(Position(10.0, 20.0, 0.0), deploy_time=next_elapsed)
    n_inpl = inplace.context.fog_of_war.deploy_decoy(Position(10.0, 20.0, 0.0), deploy_time=next_elapsed)
    assert n_ctrl.decoy_id == n_fresh.decoy_id == n_inpl.decoy_id
    assert int(n_ctrl.decoy_id.split("-")[1]) > counter_at_checkpoint
    assert fresh.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    assert inplace.context.fog_of_war.get_state() == control.context.fog_of_war.get_state()
    assert _normalize_stratagem_uuids(fresh.engine.checkpoint()) == _normalize_stratagem_uuids(
        control.engine.checkpoint(),
    )
    assert _normalize_stratagem_uuids(inplace.engine.checkpoint()) == _normalize_stratagem_uuids(
        control.engine.checkpoint(),
    )


# ---------------------------------------------------------------------------
# 3. Atomic rollback corruption matrix & single DETECTION RNG authority
# ---------------------------------------------------------------------------


def _mutate_deception_checkpoint(
    payload: dict[str, Any],
    case: str,
) -> dict[str, Any]:
    corrupt = copy.deepcopy(payload)
    fow = corrupt["context"]["fog_of_war"]
    dec = fow["deception"]
    first_id = next(iter(dec["decoys"]))
    first = dec["decoys"][first_id]

    if case == "missing_deception_key":
        del fow["deception"]
    elif case == "duplicate_rng_state":
        dec["rng_state"] = copy.deepcopy(fow["rng_state"])
    elif case == "extra_deception_key":
        dec["unexpected"] = 1
    elif case == "extra_decoy_key":
        first["unexpected"] = 1
    elif case == "noncanonical_decoy_id":
        item = dec["decoys"].pop(first_id)
        item["decoy_id"] = "d-1"
        dec["decoys"]["d-1"] = item
    elif case == "map_key_mismatch":
        first["decoy_id"] = "decoy-0099"
        dec["decoy_counter"] = 99
    elif case == "noncanonical_order":
        keys = list(dec["decoys"].keys())
        assert len(keys) >= 2
        dec["decoys"] = {k: dec["decoys"][k] for k in reversed(keys)}
    elif case == "nonmonotonic_counter":
        dec["decoy_counter"] = 0
    elif case == "bool_counter":
        dec["decoy_counter"] = True
    elif case == "missing_signature":
        del first["signature"]
    elif case == "empty_proxy_signature":
        first["signature"]["profile_id"] = ""
    elif case == "missing_signature_radar":
        del first["signature"]["radar"]
    elif case == "corrupt_signature_emissivity":
        first["signature"]["thermal"]["emissivity"] = 1.5
    elif case == "corrupt_signature_emitting_int":
        first["signature"]["electromagnetic"]["emitting"] = 1
    elif case == "corrupt_signature_negative_rcs":
        first["signature"]["radar"]["rcs_frontal_m2"] = -2.0
    elif case == "invalid_position_len":
        first["position"] = [1.0, 2.0]
    elif case == "invalid_deception_type":
        first["deception_type"] = 99
    elif case == "bool_deception_type":
        first["deception_type"] = True
    elif case == "active_zero_effectiveness":
        first["active"] = True
        first["effectiveness"] = 0.0
    elif case == "effectiveness_out_of_range":
        first["effectiveness"] = 1.25
    elif case == "active_int":
        first["active"] = 1
    elif case == "future_deploy_time":
        clock_state = corrupt["context"]["clock"]
        elapsed_s = float(clock_state["tick_count"]) * float(clock_state["tick_duration_seconds"])
        first["deploy_time"] = elapsed_s + 100.0
    elif case == "negative_deploy_time":
        first["deploy_time"] = -5.0
    elif case == "negative_degradation_rate":
        first["degradation_rate"] = -0.01
    else:
        raise AssertionError(f"Unhandled case {case}")
    return corrupt


@pytest.mark.parametrize(
    "case",
    (
        "missing_deception_key",
        "duplicate_rng_state",
        "extra_deception_key",
        "extra_decoy_key",
        "noncanonical_decoy_id",
        "map_key_mismatch",
        "noncanonical_order",
        "nonmonotonic_counter",
        "bool_counter",
        "missing_signature",
        "empty_proxy_signature",
        "missing_signature_radar",
        "corrupt_signature_emissivity",
        "corrupt_signature_emitting_int",
        "corrupt_signature_negative_rcs",
        "invalid_position_len",
        "invalid_deception_type",
        "bool_deception_type",
        "active_zero_effectiveness",
        "effectiveness_out_of_range",
        "active_int",
        "future_deploy_time",
        "negative_deploy_time",
        "negative_degradation_rate",
    ),
)
def test_production_deception_corruption_rolls_back_atomically_and_allows_retry(
    primed_deception_fixture: tuple[PreparedScenario, bytes, dict[str, Any]],
    case: str,
) -> None:
    """Every corrupt deception payload rejects atomically, leaving all owners intact and retryable."""
    prepared, valid_bytes, valid_payload = primed_deception_fixture

    # Target has distinct non-pristine live state (clock, RNG, FOW contacts, decoys, targeting, recorder)
    target = _build_session(prepared, seed=133_301, max_ticks=240)
    assert target.step() is False
    target.context.fog_of_war.deploy_decoy(
        Position(123.0, 456.0, 0.0),
        deception_type=DeceptionType.DECOY_RADAR,
        deploy_time=float(target.context.clock.elapsed.total_seconds()),
    )
    before_state = _capture_full_owner_state(target)
    before_bytes = target.engine.checkpoint()

    corrupt_payload = _mutate_deception_checkpoint(valid_payload, case)
    corrupt_bytes = json.dumps(corrupt_payload, separators=(",", ":")).encode("utf-8")

    with pytest.raises(ValueError):
        target.engine.restore(corrupt_bytes)

    assert _capture_full_owner_state(target) == before_state
    assert target.engine.checkpoint() == before_bytes

    target.engine.restore(valid_bytes)
    assert target.engine.checkpoint() == valid_bytes


def test_disabled_fow_and_versionless_checkpoints_reject_retained_deception_atomically(
    primed_deception_fixture: tuple[PreparedScenario, bytes, dict[str, Any]],
) -> None:
    """Disabled FOW and versionless legacy checkpoints fail closed on retained deception state."""
    prepared_on, _valid_bytes, valid_payload = primed_deception_fixture
    populated_deception = copy.deepcopy(valid_payload["context"]["fog_of_war"]["deception"])
    assert populated_deception["decoys"]

    # 1. Disabled FOW runtime rejects injected deception state atomically
    prepared_off = _prepare(
        _deception_scenario_config(name="phase133_off_reject", enable_fog_of_war=False),
    )
    target_off = _build_session(prepared_off, seed=133_401, max_ticks=60)
    assert target_off.step() is False
    valid_off_bytes = target_off.engine.checkpoint()
    before_off = _capture_full_owner_state(target_off)
    corrupt_off = json.loads(valid_off_bytes)
    injected_deception = copy.deepcopy(populated_deception)
    for dec in injected_deception["decoys"].values():
        dec["deploy_time"] = 5.0
    corrupt_off["context"]["fog_of_war"]["deception"] = injected_deception
    with pytest.raises(ValueError, match="disabled production fog-of-war cannot restore deception state"):
        target_off.engine.restore(json.dumps(corrupt_off).encode("utf-8"))
    assert _capture_full_owner_state(target_off) == before_off
    assert target_off.engine.checkpoint() == valid_off_bytes

    # Disabled FOW runtime also fails closed on capture if deception was manually populated
    target_off.context.fog_of_war.deploy_decoy(Position(10.0, 20.0, 0.0))
    with pytest.raises(ValueError, match="disabled production fog-of-war cannot restore deception state"):
        target_off.engine.checkpoint()

    # 2. Versionless legacy checkpoint rejects non-pristine deception state atomically
    pristine = _build_session(prepared_on, seed=133_402, max_ticks=60)
    legacy = make_versionless_legacy_morale_checkpoint(pristine.engine.get_state())
    legacy_deception = copy.deepcopy(populated_deception)
    for dec in legacy_deception["decoys"].values():
        dec["deploy_time"] = 0.0
    legacy["context"]["fog_of_war"]["deception"] = legacy_deception
    target_leg = _build_session(prepared_on, seed=133_403, max_ticks=60)
    before_leg = _capture_full_owner_state(target_leg)
    with pytest.raises(ValueError, match="Versionless fog-of-war state cannot retain deception state"):
        target_leg.engine.set_state(
            legacy,
            legacy_catalog_revision=pristine.engine.catalog_revision,
        )
    assert _capture_full_owner_state(target_leg) == before_leg


def test_detached_deception_rng_and_rem036_cop_guard_fail_closed_atomically(
    primed_deception_fixture: tuple[PreparedScenario, bytes, dict[str, Any]],
) -> None:
    """Sole DETECTION RNG authority (validate_runtime_bindings) and REM-036 COP guard remain enforced."""
    prepared, valid_bytes, _ = primed_deception_fixture

    target = _build_session(prepared, seed=133_501, max_ticks=240)
    target.engine.restore(valid_bytes)
    fog = target.context.fog_of_war
    authoritative_rng = target.context.rng_manager.get_stream(ModuleId.DETECTION)
    assert fog._deception._rng is authoritative_rng

    # Replace DeceptionEngine._rng with an equal-state detached generator -> must reject capture & restore
    detached_rng = np.random.default_rng()
    detached_rng.bit_generator.state = copy.deepcopy(authoritative_rng.bit_generator.state)
    assert detached_rng is not authoritative_rng
    fog._deception._rng = detached_rng
    with pytest.raises(ValueError, match="DeceptionEngine must share"):
        target.engine.checkpoint()
    with pytest.raises(ValueError, match="DeceptionEngine must share"):
        target.engine.restore(valid_bytes)
    fog._deception._rng = authoritative_rng
    assert target.engine.checkpoint() == valid_bytes

    # Non-DeceptionEngine substitute also rejected
    original_deception = fog._deception
    fog._deception = object()  # type: ignore[assignment]
    with pytest.raises(ValueError, match="exact DeceptionEngine"):
        target.engine.checkpoint()
    fog._deception = original_deception
    assert isinstance(fog._deception, DeceptionEngine)
    assert target.engine.checkpoint() == valid_bytes

    # REM-036 COP/data-link guard remains intact
    fog._dl_config = DataLinkConfig(enable_cop_sharing=True)
    with pytest.raises(ValueError, match="REM-036"):
        target.engine.checkpoint()
    with pytest.raises(ValueError, match="REM-036"):
        target.engine.restore(valid_bytes)
    fog._dl_config = DataLinkConfig()
    assert target.engine.checkpoint() == valid_bytes


def test_same_seed_production_deception_replay_is_byte_exact() -> None:
    """Two fresh factory-built runs with identical seed produce byte-identical deception trajectories."""
    prepared = _prepare(_deception_scenario_config())
    run_a = _build_session(prepared, seed=133_600, max_ticks=240)
    run_b = _build_session(prepared, seed=133_600, max_ticks=240)

    tick_a = _advance_to_stratagem_deception(run_a)
    tick_b = _advance_to_stratagem_deception(run_b)
    assert tick_a == tick_b
    assert run_a.context.fog_of_war.get_state() == run_b.context.fog_of_war.get_state()
    assert _normalize_stratagem_uuids(run_a.engine.checkpoint()) == _normalize_stratagem_uuids(
        run_b.engine.checkpoint(),
    )

    for _ in range(12):
        assert run_a.step() is False
        assert run_b.step() is False
    assert run_a.context.fog_of_war.get_state() == run_b.context.fog_of_war.get_state()
    assert _normalize_stratagem_uuids(run_a.engine.checkpoint()) == _normalize_stratagem_uuids(
        run_b.engine.checkpoint(),
    )
    assert run_a.context.rng_manager.get_state() == run_b.context.rng_manager.get_state()
    assert run_a.recorder.get_state() == run_b.recorder.get_state()
