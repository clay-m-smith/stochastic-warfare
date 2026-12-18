"""Production-path FOW sensor covariance, estimation, checkpoint, and exposure proofs (Phase 131 / REM-044)."""

from __future__ import annotations

import copy
import json
import math
import shutil
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from stochastic_warfare.core.indexed_rng import FOWDecisionIdentity, FOWTargetKind
from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.detection import DetectionResult
from stochastic_warfare.detection.estimation import (
    TrackCovarianceProvenance,
    TrackStatus,
)
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.detection.intel_fusion import SensorFusionCandidate
from stochastic_warfare.detection.sensors import (
    MeasurementModelKind,
    SensorLoader,
    SensorType,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import CampaignScenarioConfig
from stochastic_warfare.simulation.targeting_exposure import (
    PrivilegedFowTrackCovarianceProvenance,
    TargetingExposureScope,
    capture_targeting_exposure,
    decode_stored_targeting_exposure,
)


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PROJECT_ROOT / "data"
SUWALKI_SCENARIO = DATA_DIR / "scenarios" / "suwalki_gap" / "scenario.yaml"


def _minimal_modern_fow_config(
    *,
    name: str,
    blue_units: list[dict[str, Any]],
    red_units: list[dict[str, Any]],
    tick_duration_s: int = 5,
    enable_parallel_detection: bool = False,
    defensive_sides: list[str] | None = None,
) -> CampaignScenarioConfig:
    """Build a minimal real-catalog modern FOW scenario validated by CampaignScenarioConfig."""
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
                "width_m": 120_000,
                "height_m": 120_000,
                "cell_size_m": 1_000.0,
                "base_elevation_m": 0.0,
                "terrain_type": "open_field",
            },
            "sides": [
                {
                    "side": "blue",
                    "units": blue_units,
                },
                {
                    "side": "red",
                    "units": red_units,
                },
            ],
            "calibration_overrides": {
                "enable_fog_of_war": True,
                "enable_parallel_detection": enable_parallel_detection,
                "defensive_sides": list(defensive_sides or ["blue", "red"]),
            },
        }
    )


def _prepare_config(
    config: CampaignScenarioConfig,
    *,
    variant_id: str = "phase131-control",
) -> PreparedScenario:
    factory = SimulationRuntimeFactory()
    return factory.prepare_config(
        config,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=variant_id),),
    )


def _disarm_session(session: RuntimeSession) -> None:
    """Zero ammunition so control probes observe tracking/FOW without killing units."""
    for attachments in session.context.unit_weapons.values():
        for attachment in attachments:
            for ammo_id in attachment.weapon.ammo_state.rounds_by_type:
                attachment.weapon.ammo_state.rounds_by_type[ammo_id] = 0


def _build_control_session(
    config: CampaignScenarioConfig,
    *,
    seed: int = 131_100,
    max_ticks: int = 20,
    disarm: bool = True,
) -> RuntimeSession:
    prepared = _prepare_config(config)
    session = prepared.build(
        "phase131-control",
        seed=seed,
        max_ticks=max_ticks,
        strict_mode=True,
        record_events=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    if disarm:
        _disarm_session(session)
    return session


def _unit_frames(session: RuntimeSession) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for side in sorted(session.context.units_by_side):
        for unit in sorted(
            session.context.units_by_side[side],
            key=lambda item: item.entity_id,
        ):
            frames.append(
                {
                    "id": unit.entity_id,
                    "side": unit.side,
                    "x": float(unit.position.easting),
                    "y": float(unit.position.northing),
                    "d": int(unit.domain.value),
                    "s": int(unit.status.value),
                    "h": float(unit.heading),
                    "t": unit.unit_type,
                }
            )
    return frames


def _run_until_blue_contact(
    session: RuntimeSession,
    *,
    target_id: str,
    max_steps: int = 10,
) -> Any:
    for _ in range(max_steps):
        session.step()
        contact = session.context.fog_of_war.get_contact("blue", target_id)
        if contact is not None:
            return contact
    raise AssertionError(f"blue never detected {target_id!r} within {max_steps} ticks")


# ---------------------------------------------------------------------------
# 1. Stationary control: distinct catalog sensors -> distinct ENU covariances
# ---------------------------------------------------------------------------


def test_production_stationary_distinct_sensors_yield_distinct_anisotropic_covariances() -> None:
    """Distinct real catalog sensors observing oblique targets yield distinct anisotropic ENU covariances."""
    # Place observer at (10_000, 10_000) facing North (heading=0) and target at bearing 12 deg
    # (inside both leopard2a6 40-deg FOV and bmp2 30-deg FOV, yet strongly oblique with sin(24 deg)=0.41).
    bearing_rad = math.radians(12.0)
    target_e = 1_500.0 * math.sin(bearing_rad)
    target_n = 1_500.0 * math.cos(bearing_rad)
    results: dict[str, tuple[np.ndarray, TrackCovarianceProvenance]] = {}

    for label, blue_spec, red_spec in (
        (
            "thermal_tank",
            {
                "unit_type": "leopard2a6",
                "count": 1,
                "position": [10_000.0, 10_000.0],
            },
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_000.0 + target_e, 10_000.0 + target_n],
            },
        ),
        (
            "visual_ifv",
            {
                "unit_type": "bmp2",
                "count": 1,
                "position": [10_000.0, 10_000.0],
            },
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_000.0 + target_e, 10_000.0 + target_n],
            },
        ),
        (
            "air_radar",
            {
                "unit_type": "f16c",
                "count": 1,
                "position": [10_000.0, 10_000.0, 3_000.0],
            },
            {
                "unit_type": "su27s",
                "count": 1,
                "position": [
                    10_000.0 + 3_000.0 * math.sin(bearing_rad),
                    10_000.0 + 3_000.0 * math.cos(bearing_rad),
                    3_000.0,
                ],
            },
        ),
    ):
        config = _minimal_modern_fow_config(
            name=f"phase131-stationary-{label}",
            blue_units=[blue_spec],
            red_units=[red_spec],
        )
        session = _build_control_session(config, seed=131_101)
        red_id = session.context.units_by_side["red"][0].entity_id
        contact = _run_until_blue_contact(session, target_id=red_id, max_steps=6)
        cov = contact.track.state.covariance[:2, :2].copy()
        prov = contact.track.covariance_provenance
        assert prov is not None
        assert prov.sensor_id in contact.reporting_sensors
        assert prov.model_kind is MeasurementModelKind.POLAR_RANGE_BEARING
        assert prov.citation
        assert np.all(np.isfinite(cov))
        np.testing.assert_allclose(cov, cov.T, rtol=1e-12, atol=1e-12)
        assert float(np.min(np.linalg.eigvalsh(cov))) > 0.0
        # Genuine anisotropic ENU covariance at oblique bearing (non-zero off-diagonal!)
        assert abs(cov[0, 1]) > 1e-3, f"{label} unexpectedly isotropic: {cov}"
        results[label] = (cov, prov)

    # Distinct catalog sensors produce distinct sensor_ids and strictly different covariance scales
    thermal_cov, thermal_prov = results["thermal_tank"]
    visual_cov, visual_prov = results["visual_ifv"]
    radar_cov, radar_prov = results["air_radar"]

    assert len({thermal_prov.sensor_id, visual_prov.sensor_id, radar_prov.sensor_id}) == 3
    # Thermal/LRF tank sight at 1.5 km is dramatically tighter than unaided visual range estimation
    assert float(np.trace(thermal_cov)) < float(np.trace(visual_cov))
    # Neither matches the retired generic (0.05 * 1500)^2 = 5625 isotropic variance
    retired_iso_var = (0.05 * 1_500.0) ** 2
    assert not math.isclose(thermal_cov[0, 0], retired_iso_var, rel_tol=0.1)
    assert not math.isclose(visual_cov[0, 0], retired_iso_var, rel_tol=0.1)


# ---------------------------------------------------------------------------
# 2. Crossing & accelerating controls: elapsed-time prediction & process noise
# ---------------------------------------------------------------------------


def test_production_crossing_and_accelerating_targets_respect_dt_and_process_noise() -> None:
    """Crossing and accelerating targets exercise detached dt prediction and process_noise_std ownership."""
    # Crossing target: ground radar/tank observes a moving target traversing East at 15 m/s.
    # Compare two distinct EstimationConfig.process_noise_std values while verifying identical RNG state.
    def _run_maneuver(process_noise_std: float) -> tuple[Any, dict[str, Any]]:
        config = _minimal_modern_fow_config(
            name="phase131-crossing-accel",
            blue_units=[
                {
                    "unit_type": "leopard2a6",
                    "count": 1,
                    "position": [10_000.0, 10_000.0],
                }
            ],
            red_units=[
                {
                    "unit_type": "t90a",
                    "count": 1,
                    "position": [10_000.0, 11_500.0],
                }
            ],
            tick_duration_s=5,
        )
        session = _build_control_session(config, seed=131_202)
        # Set explicit process_noise_std on the production estimator config
        session.context.fog_of_war._estimator._config.process_noise_std = process_noise_std
        red_unit = session.context.units_by_side["red"][0]
        history: list[tuple[float, np.ndarray, np.ndarray, TrackCovarianceProvenance]] = []

        for tick in range(8):
            # Constant-velocity crossing for ticks 0..3, then accelerate North (maneuver) for ticks 4..7
            if tick <= 3:
                red_unit.position = Position(10_000.0 + float(tick * 60.0), 11_500.0, 0.0)
            else:
                dt_accel = tick - 3
                red_unit.position = Position(
                    10_180.0 + float(dt_accel * 60.0),
                    11_500.0 + float(20.0 * dt_accel * dt_accel),
                    0.0,
                )
            session.step()
            contact = session.context.fog_of_war.get_contact("blue", red_unit.entity_id)
            if contact is not None:
                assert contact.track.covariance_provenance is not None
                history.append(
                    (
                        float(contact.track.state.last_update_time),
                        contact.track.state.velocity.copy(),
                        contact.track.state.covariance.copy(),
                        contact.track.covariance_provenance,
                    )
                )
        return history, copy.deepcopy(session.context.rng_manager.get_state())

    low_q_history, low_q_rng = _run_maneuver(1.0)
    high_q_history, high_q_rng = _run_maneuver(8.0)

    assert len(low_q_history) >= 5
    assert len(high_q_history) >= 5
    # Process noise is strictly deterministic — exact RNG stream state is bit-identical!
    assert low_q_rng == high_q_rng

    # Subsequent hits record positive elapsed prediction dt == tick_duration_s (5.0)
    assert low_q_history[0][3].last_prediction_dt_s == 0.0
    assert any(entry[3].last_prediction_dt_s == pytest.approx(5.0) for entry in low_q_history[1:])
    assert low_q_history[-1][3].process_noise_std_mps2 == pytest.approx(1.0)
    assert high_q_history[-1][3].process_noise_std_mps2 == pytest.approx(8.0)

    # Velocity estimator tracks positive eastward motion on the crossing leg
    assert low_q_history[3][1][0] > 4.0
    # Higher process noise produces strictly larger predicted/posterior covariance trace
    assert float(np.trace(high_q_history[-1][2][:2, :2])) > float(
        np.trace(low_q_history[-1][2][:2, :2])
    )


# ---------------------------------------------------------------------------
# 3. Zero/short-range control
# ---------------------------------------------------------------------------


def test_production_zero_range_coincident_contact_is_finite_azimuth_averaged() -> None:
    """Coincident observer and target through production FOW produce exact azimuth-averaged covariance."""
    config = _minimal_modern_fow_config(
        name="phase131-zero-range",
        blue_units=[
            {
                "unit_type": "leopard2a6",
                "count": 1,
                "position": [10_500.0, 10_500.0],
            }
        ],
        red_units=[
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_500.0, 10_500.0],
            }
        ],
    )
    session = _build_control_session(config, seed=131_303)
    red_id = session.context.units_by_side["red"][0].entity_id
    contact = _run_until_blue_contact(session, target_id=red_id, max_steps=4)

    prov = contact.track.covariance_provenance
    assert prov is not None
    assert prov.conversion_method == "zero_range_azimuth_averaged"
    cov = contact.track.state.covariance[:2, :2]
    assert np.all(np.isfinite(cov))
    assert cov[0, 0] > 0.0
    assert cov[0, 0] == pytest.approx(cov[1, 1], rel=1e-12, abs=1e-12)
    assert cov[0, 1] == pytest.approx(0.0, abs=1e-12)
    # Exactly 0.5 * sigma_r^2 * I_2 (no hidden 1 m floor substitution)
    assert cov[0, 0] == pytest.approx(0.5 * prov.range_sigma_m ** 2, rel=1e-12)


# ---------------------------------------------------------------------------
# 4. Gated replacement, stale/coasting lifecycle, and reordered timestamps
# ---------------------------------------------------------------------------


def test_production_gated_replacement_coasting_and_reordered_timestamp_rejection() -> None:
    """Gated jump allocates fresh bounded track; disappearance coasts to LOST; reordered timestamp fails closed."""
    config = _minimal_modern_fow_config(
        name="phase131-gate-coast-reorder",
        blue_units=[
            {
                "unit_type": "leopard2a6",
                "count": 1,
                "position": [10_000.0, 10_000.0],
            }
        ],
        red_units=[
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_200.0, 11_000.0],
            }
        ],
        tick_duration_s=5,
    )
    session = _build_control_session(config, seed=131_404)
    fow = session.context.fog_of_war
    red_unit = session.context.units_by_side["red"][0]

    # Establish initial track
    initial = _run_until_blue_contact(session, target_id=red_unit.entity_id, max_steps=5)
    first_track_id = initial.track.track_id
    assert first_track_id == "fow-track-0001"

    # Reordered (older) observation timestamp must fail closed BEFORE mutating fusion state
    before_fusion = fow.intel_fusion.get_state()
    sensor_loader = SensorLoader(DATA_DIR / "sensors")
    thermal_def = sensor_loader.load_definition(DATA_DIR / "sensors" / "thermal_sight.yaml")
    stale_candidate = SensorFusionCandidate(
        identity=FOWDecisionIdentity(
            engine_tick=99,
            reporting_side="blue",
            observer_unit_id=session.context.units_by_side["blue"][0].entity_id,
            source_equipment_index=0,
            sensor_id=thermal_def.sensor_id,
            modeled_role="thermal_sight",
            target_kind=FOWTargetKind.UNIT,
            target_id=red_unit.entity_id,
        ),
        detection=DetectionResult(True, 0.9, 15.0, 1_000.0, SensorType.THERMAL, 53.0, horizontal_range_m=1_000.0),
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.7),
        observer_position=Position(0.0, 0.0, 0.0),
        observation_time_s=max(0.0, initial.track.state.last_update_time - 1.0),
        measurement_model=thermal_def.measurement_model,
    )
    if initial.track.state.last_update_time == 0.0:
        # Advance one tick so last_update_time > 0 before testing backward timestamp
        session.step()
        initial = fow.get_contact("blue", red_unit.entity_id)
        assert initial is not None
        before_fusion = fow.intel_fusion.get_state()
        stale_candidate = SensorFusionCandidate(
            identity=stale_candidate.identity,
            detection=stale_candidate.detection,
            contact_info=stale_candidate.contact_info,
            observer_position=stale_candidate.observer_position,
            observation_time_s=0.0,
            measurement_model=thermal_def.measurement_model,
        )
    with pytest.raises(ValueError, match="elapsed prediction must be non-negative"):
        fow.intel_fusion.submit_sensor_detection_batch_with_outcome(
            (stale_candidate,),
            contact_id=initial.track.track_id,
        )
    assert fow.intel_fusion.get_state() == before_fusion

    # Gated replacement: jump target 2.5 km downrange inside 40-deg FOV (far outside 99% gate of ~15 m thermal sight)
    red_unit.position = Position(10_400.0, 13_500.0, 0.0)
    replaced = None
    for _ in range(5):
        session.step()
        current = fow.get_contact("blue", red_unit.entity_id)
        if current is not None and current.track.track_id != first_track_id:
            replaced = current
            break
    assert replaced is not None
    assert replaced.track.track_id == "fow-track-0002"
    assert replaced.track.hits == 1
    assert replaced.track.covariance_provenance is not None
    assert replaced.track.covariance_provenance.last_prediction_dt_s == 0.0
    # Zero orphan tracks in blue namespace
    assert tuple(fow.intel_fusion.get_tracks("blue")) == ("fow-track-0002",)

    # Coasting & loss lifecycle: promote to CONFIRMED then move far out of sensor range
    for _ in range(3):
        session.step()
    confirmed = fow.get_contact("blue", red_unit.entity_id)
    assert confirmed is not None and confirmed.track.status is TrackStatus.CONFIRMED

    # Configure short timeouts on the production estimator to observe CONFIRMED -> COASTING -> LOST
    # Place target 2 km behind the observer's 40-deg forward FOV so the tactical 5 s battle stays
    # active while detections cease.
    fow._estimator._config.coast_timeout_s = 10.0
    fow._estimator._config.lost_timeout_s = 25.0
    red_unit.position = Position(10_000.0, 8_000.0, 0.0)

    saw_coasting = False
    saw_lost = False
    for _ in range(10):
        session.step()
        c = fow.get_contact("blue", red_unit.entity_id)
        if c is None:
            saw_lost = True
            break
        if c.track.status is TrackStatus.COASTING:
            saw_coasting = True
    assert saw_coasting is True
    assert saw_lost is True
    assert fow.get_world_view("blue").contacts == {}
    assert fow.intel_fusion.get_tracks("blue")["fow-track-0002"].status is TrackStatus.LOST


# ---------------------------------------------------------------------------
# 5. Bearing-only production control + parallel vs sequential determinism
# ---------------------------------------------------------------------------


def test_suwalki_gap_production_bearing_only_and_parallel_determinism() -> None:
    """Real suwalki_gap FOW run produces sourced bearing_only LOB tracks and parallel == sequential."""
    factory = SimulationRuntimeFactory()
    seq_prepared = factory.prepare(
        SUWALKI_SCENARIO,
        DATA_DIR,
        variants=(
            AnalysisVariant(
                variant_id="seq",
                calibration_patch={"enable_parallel_detection": False},
            ),
            AnalysisVariant(
                variant_id="par",
                calibration_patch={"enable_parallel_detection": True},
            ),
        ),
    )

    seq = seq_prepared.build("seq", seed=42, max_ticks=6, strict_mode=True, record_events=True)
    par = seq_prepared.build("par", seed=42, max_ticks=6, strict_mode=True, record_events=True)
    assert seq.recorder is not None and par.recorder is not None
    seq.recorder.start()
    par.recorder.start()

    for _ in range(5):
        seq.step()
        par.step()

    # Exact determinism across parallel vs sequential detection (excluding the enable_parallel_detection flag itself)
    assert seq.context.fog_of_war.get_state() == par.context.fog_of_war.get_state()
    assert seq.context.rng_manager.get_state() == par.context.rng_manager.get_state()
    assert seq.recorder.get_state() == par.recorder.get_state()
    assert seq.context.clock.get_state() == par.context.clock.get_state()

    # Verify live FOW contacts carry non-None sourced provenance, including bearing_only esm_suite
    all_contacts = [
        (side, cid, contact)
        for side in sorted(seq.context.units_by_side)
        for cid, contact in sorted(seq.context.fog_of_war.get_world_view(side).contacts.items())
    ]
    assert all_contacts, "expected live FOW contacts in suwalki_gap"
    bearing_only_contacts = []
    polar_contacts = []
    for _side, _cid, contact in all_contacts:
        prov = contact.track.covariance_provenance
        assert prov is not None
        assert prov.sensor_id in contact.reporting_sensors
        cov2 = contact.track.state.covariance[:2, :2]
        assert np.all(np.isfinite(cov2))
        np.testing.assert_allclose(cov2, cov2.T, rtol=1e-12, atol=1e-12)
        assert float(np.min(np.linalg.eigvalsh(cov2))) >= -1e-10
        if prov.model_kind is MeasurementModelKind.BEARING_ONLY:
            bearing_only_contacts.append((contact, prov))
        elif prov.model_kind is MeasurementModelKind.POLAR_RANGE_BEARING:
            polar_contacts.append((contact, prov))

    assert bearing_only_contacts, "expected passive bearing_only ESM contacts in suwalki_gap"
    assert polar_contacts, "expected active/optical polar_range_bearing contacts in suwalki_gap"
    # Passive bearing-only LOB measurements are strongly anisotropic (never the old isotropic blob!).
    # Pure bearing-only tracks (no ranged sensor updates) preserve anisotropic posteriors, while
    # cross-sensor tracks fused with a ranged optical viewer shrink posterior trace below a single LOB.
    pure_bearing_only_contacts = []
    for contact, prov in bearing_only_contacts:
        assert prov.conversion_method == "bearing_only_uniform_envelope_lob"
        meas_cov = np.asarray(prov.measurement_covariance_m2, dtype=np.float64)
        meas_eigvals = np.sort(np.linalg.eigvalsh(meas_cov))
        assert meas_eigvals[1] / max(meas_eigvals[0], 1e-12) > 50.0
        post_cov = contact.track.state.covariance[:2, :2]
        post_eigvals = np.sort(np.linalg.eigvalsh(post_cov))
        if set(contact.reporting_sensors) == {prov.sensor_id}:
            pure_bearing_only_contacts.append(contact)
            assert post_eigvals[1] / max(post_eigvals[0], 1e-12) > 1.2
        else:
            assert float(np.trace(post_cov)) < float(np.trace(meas_cov))
    assert len(pure_bearing_only_contacts) >= 3


def test_production_ranged_sensor_outranks_bearing_only_in_same_epoch_fow() -> None:
    """When both esm_suite and ranged radar detect the same target in one tick, radar owns track covariance."""
    config = _minimal_modern_fow_config(
        name="phase131-esm-vs-radar",
        blue_units=[
            {
                "unit_type": "ea18g",  # Carries both apg68_radar (ranged) and esm_suite (bearing_only)
                "count": 1,
                "position": [10_000.0, 10_000.0, 3_000.0],
            }
        ],
        red_units=[
            {
                "unit_type": "su27s",  # Active radar emitter inside 120-deg forward FOV & tactical battle radius
                "count": 1,
                "position": [10_800.0, 13_000.0, 3_000.0],
            }
        ],
    )
    session = _build_control_session(config, seed=131_505)
    red_id = session.context.units_by_side["red"][0].entity_id

    saw_combined = False
    for _ in range(6):
        session.step()
        contact = session.context.fog_of_war.get_contact("blue", red_id)
        witnesses = session.context.fog_of_war.get_current_detection_witnesses("blue")
        same_epoch_sensors = {
            witness.sensor_id for witness in witnesses if witness.target_id == red_id
        }
        if (
            contact is not None
            and {"apg68_radar", "esm_suite"} <= set(contact.reporting_sensors)
            and {"apg68_radar", "esm_suite"} <= same_epoch_sensors
        ):
            prov = contact.track.covariance_provenance
            assert prov is not None
            assert prov.sensor_id == "apg68_radar"
            assert prov.model_kind is MeasurementModelKind.POLAR_RANGE_BEARING
            saw_combined = True
            break
    assert saw_combined is True


# ---------------------------------------------------------------------------
# 6. Fresh & in-place v119 checkpoint continuation + corruption matrix
# ---------------------------------------------------------------------------


def test_production_v119_checkpoint_fresh_and_inplace_continuation_exact() -> None:
    """Whole-checkpoint continuation (fresh and in-place) preserves exact v119 covariance & provenance."""
    assert _CHECKPOINT_VERSION == 119

    config = _minimal_modern_fow_config(
        name="phase131-checkpoint-continuation",
        blue_units=[
            {
                "unit_type": "leopard2a6",
                "count": 1,
                "position": [10_000.0, 10_000.0],
            },
            {
                "unit_type": "ea18g",
                "count": 1,
                "position": [15_000.0, 10_000.0, 4_000.0],
            },
        ],
        red_units=[
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_200.0, 11_200.0],
            },
            {
                "unit_type": "su27s",
                "count": 1,
                "position": [20_000.0, 25_000.0, 4_000.0],
            },
        ],
    )
    prepared = _prepare_config(config)

    # Uninterrupted control run: 7 ticks
    control = prepared.build("phase131-control", seed=131_606, max_ticks=20, strict_mode=True, record_events=True)
    assert control.recorder is not None
    control.recorder.start()
    _disarm_session(control)

    for _ in range(3):
        control.step()
    checkpoint_bytes = control.engine.checkpoint()
    raw_checkpoint = json.loads(checkpoint_bytes.decode("utf-8"))
    assert raw_checkpoint["checkpoint_version"] == 119
    for _ in range(4):
        control.step()
    expected_final_bytes = control.engine.checkpoint()

    # A. Fresh restore from tick 3 -> continue to tick 7
    fresh = prepared.build("phase131-control", seed=131_606, max_ticks=20, strict_mode=True, record_events=True)
    assert fresh.recorder is not None
    fresh.recorder.start()
    fresh.engine.restore(checkpoint_bytes)
    for _ in range(4):
        fresh.step()
    assert fresh.engine.checkpoint() == expected_final_bytes

    # B. In-place restore onto a dirty session (different seed, advanced 5 ticks) -> continue to tick 7
    dirty = prepared.build("phase131-control", seed=999_999, max_ticks=20, strict_mode=True, record_events=True)
    assert dirty.recorder is not None
    dirty.recorder.start()
    for _ in range(5):
        dirty.step()
    dirty.engine.restore(checkpoint_bytes)
    for _ in range(4):
        dirty.step()
    assert dirty.engine.checkpoint() == expected_final_bytes


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_provenance_key",
        "null_provenance",
        "sensor_not_in_reporting_sensors",
        "process_noise_mismatch",
        "non_psd_measurement_covariance",
        "dt_exceeds_span",
        "single_hit_nonzero_dt",
        "non_psd_track_covariance",
    ),
)
def test_production_v119_checkpoint_covariance_corruption_rejects_atomically_with_retry(
    mutation: str,
) -> None:
    """Corrupting FOW covariance/provenance in v119 checkpoint fails atomically and allows clean retry."""
    config = _minimal_modern_fow_config(
        name="phase131-checkpoint-corrupt",
        blue_units=[
            {
                "unit_type": "leopard2a6",
                "count": 1,
                "position": [10_000.0, 10_000.0],
            }
        ],
        red_units=[
            {
                "unit_type": "t90a",
                "count": 1,
                "position": [10_200.0, 11_200.0],
            }
        ],
    )
    prepared = _prepare_config(config)
    source = prepared.build("phase131-control", seed=131_707, max_ticks=15, strict_mode=True, record_events=True)
    assert source.recorder is not None
    source.recorder.start()
    _disarm_session(source)
    red_id = source.context.units_by_side["red"][0].entity_id
    _run_until_blue_contact(source, target_id=red_id, max_steps=4)
    valid_bytes = source.engine.checkpoint()
    valid_state = json.loads(valid_bytes.decode("utf-8"))

    corrupted = copy.deepcopy(valid_state)
    fow_state = corrupted["context"]["fog_of_war"]
    blue_contact = fow_state["world_views"]["blue"]["contacts"][red_id]
    track_id = blue_contact["track"]["track_id"]
    fusion_track = fow_state["intel_fusion"]["tracks"]["blue"][track_id]

    for target_track in (blue_contact["track"], fusion_track):
        if mutation == "missing_provenance_key":
            del target_track["covariance_provenance"]
        elif mutation == "null_provenance":
            target_track["covariance_provenance"] = None
        elif mutation == "sensor_not_in_reporting_sensors":
            target_track["covariance_provenance"]["sensor_id"] = "unreported_radar"
        elif mutation == "process_noise_mismatch":
            target_track["covariance_provenance"]["process_noise_std_mps2"] = 999.0
        elif mutation == "non_psd_measurement_covariance":
            target_track["covariance_provenance"]["measurement_covariance_m2"] = [
                [1.0, 20.0],
                [20.0, 1.0],
            ]
        elif mutation == "dt_exceeds_span":
            target_track["covariance_provenance"]["last_prediction_dt_s"] = 500.0
        elif mutation == "single_hit_nonzero_dt":
            target_track["hits"] = 1
            target_track["status"] = int(TrackStatus.TENTATIVE)
            target_track["covariance_provenance"]["last_prediction_dt_s"] = 5.0
            blue_contact["first_detected_time"] = 0.0
            blue_contact["last_sensor_contact_time"] = 10.0
            target_track["state"]["last_update_time"] = 10.0
        elif mutation == "non_psd_track_covariance":
            target_track["state"]["covariance"][0][1] = 1e9
            target_track["state"]["covariance"][1][0] = 1e9

    corrupt_bytes = json.dumps(corrupted, separators=(",", ":"), sort_keys=True).encode("utf-8")

    # Restore target is already live with its own valid state
    live = prepared.build("phase131-control", seed=131_708, max_ticks=15, strict_mode=True, record_events=True)
    assert live.recorder is not None
    live.recorder.start()
    _disarm_session(live)
    live.step()
    before_bytes = live.engine.checkpoint()

    with pytest.raises(ValueError):
        live.engine.restore(corrupt_bytes)

    # Zero mutation on live runtime after rejected restore
    assert live.engine.checkpoint() == before_bytes

    # Clean retry with valid checkpoint succeeds identically
    live.engine.restore(valid_bytes)
    assert live.engine.checkpoint() == valid_bytes


# ---------------------------------------------------------------------------
# 7. Privileged vs SIDE_FOW targeting exposure provenance & privacy
# ---------------------------------------------------------------------------


def test_production_targeting_exposure_exposes_privileged_covariance_without_side_fow_leak() -> None:
    """Privileged exposure carries exact covariance/provenance; SIDE_FOW stays 100% leak-free."""
    factory = SimulationRuntimeFactory()
    prepared = factory.prepare(
        SUWALKI_SCENARIO,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id="exposure"),),
    )
    session = prepared.build("exposure", seed=42, max_ticks=6, strict_mode=True, record_events=True)
    assert session.recorder is not None
    session.recorder.start()
    for _ in range(4):
        session.step()

    tick = session.context.clock.tick_count
    sides = tuple(sorted(session.context.units_by_side))
    bundle = capture_targeting_exposure(
        engine_tick=tick,
        runtime=session.context.tactical_targeting,
        fog_of_war=session.context.fog_of_war,
        fog_of_war_enabled=True,
        viewer_sides=sides,
    )
    assert bundle.privileged_fow_covariance_provenance
    assert len(bundle.privileged_fow_covariance_provenance) == len(bundle.privileged_fow_associations)

    unit_frames = _unit_frames(session)
    wire = bundle.to_wire(unit_frames=unit_frames, fog_of_war_enabled=True)
    wire["tick"] = tick
    wire["units"] = unit_frames

    # 1. Privileged root exposes full covariance & sensor provenance and round-trips losslessly
    assert "privileged_fow_covariance_provenance" in wire
    decoded = decode_stored_targeting_exposure(engine_tick=tick, stored_frame=wire)
    assert decoded.bundle == bundle

    first_entry = decoded.bundle.privileged_fow_covariance_provenance[0]
    assert isinstance(first_entry, PrivilegedFowTrackCovarianceProvenance)
    assert first_entry.provenance.citation
    assert first_entry.provenance.sensor_id
    assert first_entry.position_uncertainty_m == pytest.approx(
        math.sqrt(first_entry.covariance[0][0] + first_entry.covariance[1][1]),
        rel=1e-9,
    )

    # 2. SIDE_FOW projections leak ZERO covariance, sensor IDs, citations, or enemy unit IDs
    for side in sides:
        side_wire = wire["side_fow"][side]
        assert side_wire["scope"] == TargetingExposureScope.SIDE_FOW.value
        assert "privileged_fow_covariance_provenance" not in side_wire
        serialized_side = json.dumps(side_wire, sort_keys=True)
        assert "covariance_provenance" not in serialized_side
        assert "measurement_covariance_m2" not in serialized_side
        assert "range_sigma_m" not in serialized_side
        assert "bearing_sigma_deg" not in serialized_side
        assert "citation" not in serialized_side
        assert "model_basis" not in serialized_side
        assert "process_noise_std_mps2" not in serialized_side
        for entry in bundle.privileged_fow_covariance_provenance:
            assert entry.provenance.sensor_id not in serialized_side
            assert entry.provenance.citation not in serialized_side
        for other_side in sides:
            if other_side == side:
                continue
            for enemy_unit in session.context.units_by_side[other_side]:
                assert enemy_unit.entity_id not in serialized_side

    # 3. Tamper matrix on stored privileged covariance provenance fails closed
    # (a) Stripping one target's provenance rejects
    stripped = copy.deepcopy(wire)
    stripped_side = first_entry.reporting_side
    del stripped["privileged_fow_covariance_provenance"][stripped_side][first_entry.target_id]
    with pytest.raises(ValueError, match="disagree with track associations"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=stripped)

    # (b) Mismatched position_uncertainty_m vs PublicTrackExposure rejects
    bad_unc = copy.deepcopy(wire)
    bad_unc["privileged_fow_covariance_provenance"][stripped_side][first_entry.target_id][
        "position_uncertainty_m"
    ] = first_entry.position_uncertainty_m + 50.0
    with pytest.raises(ValueError, match="disagrees with covariance trace"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=bad_unc)

    # (c) Non-PSD 4x4 covariance rejects
    bad_psd = copy.deepcopy(wire)
    cov_list = bad_psd["privileged_fow_covariance_provenance"][stripped_side][first_entry.target_id]["covariance"]
    cov_list[0][1] = 1e12
    cov_list[1][0] = 1e12
    with pytest.raises(ValueError, match="positive semidefinite"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=bad_psd)

    # (d) Injecting covariance provenance into SIDE_FOW rejects
    leaked_side = copy.deepcopy(wire)
    leaked_side["side_fow"][stripped_side]["privileged_fow_covariance_provenance"] = {}
    with pytest.raises(ValueError, match="invalid key topology"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=leaked_side)

    # (e) Coherently scaled covariance + uncertainty disagreeing with PublicTrackExposure rejects
    scaled = copy.deepcopy(wire)
    scaled_entry = scaled["privileged_fow_covariance_provenance"][stripped_side][first_entry.target_id]
    scaled_entry["covariance"] = [
        [float(val) * 4.0 for val in row] for row in scaled_entry["covariance"]
    ]
    scaled_entry["position_uncertainty_m"] = float(scaled_entry["position_uncertainty_m"]) * 2.0
    with pytest.raises(ValueError, match="disagrees with public track uncertainty"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=scaled)

    # (f) Non-empty privileged_fow_covariance_provenance on a non-FOW frame rejects
    non_fow = copy.deepcopy(wire)
    non_fow["fog_of_war_enabled"] = False
    non_fow["side_fow_available"] = False
    non_fow["side_fow"] = {}
    non_fow["side_fow_associations"] = {}
    non_fow["targeting"] = []
    non_fow["targeting_outcomes"] = []
    non_fow["privileged_selection_provenance"] = []
    with pytest.raises(ValueError, match="must contain empty SIDE_FOW envelopes"):
        decode_stored_targeting_exposure(engine_tick=tick, stored_frame=non_fow)


# ---------------------------------------------------------------------------
# 8. Strict scripts/validate_scenario_data.py sensor catalog validation
# ---------------------------------------------------------------------------


def test_validate_scenario_data_sensor_catalog_and_single_file_fail_closed(
    tmp_path: Path,
) -> None:
    """scripts/validate_scenario_data.py enforces strict sensor measurement_model coverage."""
    from scripts.validate_scenario_data import (
        validate_sensor_catalogs,
        validate_sensor_yaml,
    )

    result, stats = validate_sensor_catalogs()
    assert result.ok, result.errors
    assert stats.sensors == 51
    assert stats.base_sensors == 35
    assert stats.era_sensors == 16
    assert stats.polar_range_bearing == 44
    assert stats.bearing_only == 7
    assert stats.unsupported_positional_fusion == 0

    sensors_dir = tmp_path / "sensors"
    sensors_dir.mkdir()
    bad_yaml = sensors_dir / "bad_sensor.yaml"
    bad_yaml.write_text(
        "\n".join(
            [
                "sensor_id: bad_sensor",
                "sensor_type: RADAR",
                "display_name: Bad Sensor",
                "max_range_m: 10000.0",
                "detection_threshold: 10.0",
            ]
        ),
        encoding="utf-8",
    )
    bad_result = validate_sensor_yaml(bad_yaml)
    assert not bad_result.ok
    assert any("sourced measurement_model" in err for err in bad_result.errors)

    # Valid bearing_only sensor YAML outside PROJECT_ROOT must succeed without relative_to crash
    external_esm = sensors_dir / "esm_suite_copy.yaml"
    shutil.copyfile(DATA_DIR / "sensors" / "esm_suite.yaml", external_esm)
    ext_result = validate_sensor_yaml(external_esm)
    assert ext_result.ok, ext_result.errors
    assert any("bearing_only" in entry and "esm_suite" in entry for entry in ext_result.classifications)
