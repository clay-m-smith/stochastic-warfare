"""Unit tests for sourced per-sensor measurement covariance & estimation (Phase 131 / REM-044)."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from stochastic_warfare.core.indexed_rng import FOWDecisionIdentity, FOWTargetKind
from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.detection import DetectionResult
from stochastic_warfare.detection.estimation import (
    EstimationConfig,
    StateEstimator,
    TrackCovarianceProvenance,
    UnsupportedSensorCovarianceError,
    convert_polar_measurement_to_enu,
    validate_psd_covariance_2x2,
)
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.detection.intel_fusion import (
    IntelFusionEngine,
    SensorFusionCandidate,
)
from stochastic_warfare.detection.sensors import (
    BearingOnlyMeasurementModel,
    ExactNoiseFreeMeasurementModel,
    MeasurementModelKind,
    MeasurementModelProvenance,
    MeasurementOperatingEnvelope,
    MeasurementSourceTier,
    PolarRangeBearingMeasurementModel,
    SensorDefinition,
    SensorLoader,
    SensorType,
    UnsupportedPositionalMeasurementModel,
)


PROJECT_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = PROJECT_ROOT / "data"


def _provenance(
    *,
    tier: MeasurementSourceTier = MeasurementSourceTier.TIER_2,
    citation: str = "Skolnik, Radar Handbook, 3rd ed.",
    model_basis: str = "Test polar sensor measurement model.",
    assumptions: str = "Unit test assumption.",
) -> MeasurementModelProvenance:
    return MeasurementModelProvenance(
        source_tier=tier,
        citation=citation,
        model_basis=model_basis,
        assumptions=assumptions,
    )


def _polar_model(
    *,
    range_sigma_floor_m: float = 15.0,
    range_sigma_fraction: float = 0.001,
    bearing_sigma_deg: float = 0.2,
    range_bearing_correlation: float = 0.0,
    min_range_m: float = 0.0,
    max_range_m: float = 100_000.0,
    range_basis: str = "slant_3d",
) -> PolarRangeBearingMeasurementModel:
    return PolarRangeBearingMeasurementModel(
        kind=MeasurementModelKind.POLAR_RANGE_BEARING,
        range_sigma_floor_m=range_sigma_floor_m,
        range_sigma_fraction=range_sigma_fraction,
        bearing_sigma_deg=bearing_sigma_deg,
        range_bearing_correlation=range_bearing_correlation,
        operating_envelope=MeasurementOperatingEnvelope(
            min_range_m=min_range_m,
            max_range_m=max_range_m,
            range_basis=range_basis,
        ),
        provenance=_provenance(),
    )


def _bearing_only_model(
    *,
    bearing_sigma_deg: float = 2.0,
    min_range_m: float = 0.0,
    max_range_m: float = 200_000.0,
) -> BearingOnlyMeasurementModel:
    return BearingOnlyMeasurementModel(
        kind=MeasurementModelKind.BEARING_ONLY,
        bearing_sigma_deg=bearing_sigma_deg,
        operating_envelope=MeasurementOperatingEnvelope(
            min_range_m=min_range_m,
            max_range_m=max_range_m,
            range_basis="horizontal_enu",
        ),
        provenance=_provenance(
            citation="NAWCWD TP 8347, Electronic Warfare and Radar Systems Engineering Handbook",
            model_basis="Passive bearing-only AoA line-of-bearing model.",
        ),
    )


def _exact_model(max_range_m: float = 50_000.0) -> ExactNoiseFreeMeasurementModel:
    return ExactNoiseFreeMeasurementModel(
        kind=MeasurementModelKind.EXACT_NOISE_FREE,
        operating_envelope=MeasurementOperatingEnvelope(
            min_range_m=0.0,
            max_range_m=max_range_m,
            range_basis="horizontal_enu",
        ),
        provenance=_provenance(
            citation="Exact zero-noise estimator test fixture",
            model_basis="Noise-free exact positional observation contract.",
        ),
    )


def _unsupported_model() -> UnsupportedPositionalMeasurementModel:
    return UnsupportedPositionalMeasurementModel(
        kind=MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION,
        unsupported_reason="Sensor provides non-positional trigger only without range or azimuth.",
        provenance=_provenance(
            citation="Non-positional warning sensor reference",
            model_basis="Explicitly unsupported positional fusion classification.",
        ),
    )


def _jacobian_covariance(
    horizontal_range_m: float,
    bearing_deg: float,
    sigma_r: float,
    sigma_theta_rad: float,
    rho: float = 0.0,
) -> np.ndarray:
    """First-order polar-to-ENU Jacobian covariance J Sigma_polar J^T."""
    theta = math.radians(bearing_deg)
    s = math.sin(theta)
    c = math.cos(theta)
    J = np.array(
        [
            [s, horizontal_range_m * c],
            [c, -horizontal_range_m * s],
        ],
        dtype=np.float64,
    )
    Sigma_p = np.array(
        [
            [sigma_r * sigma_r, rho * sigma_r * sigma_theta_rad],
            [rho * sigma_r * sigma_theta_rad, sigma_theta_rad * sigma_theta_rad],
        ],
        dtype=np.float64,
    )
    return J @ Sigma_p @ J.T


# ---------------------------------------------------------------------------
# 1. Catalog coverage and strict YAML validation
# ---------------------------------------------------------------------------


def test_all_51_catalog_sensor_yamls_have_sourced_measurement_models() -> None:
    """Every base and era sensor YAML declares a valid, sourced measurement_model."""
    sensor_dirs = [DATA_DIR / "sensors"] + sorted((DATA_DIR / "eras").glob("*/sensors"))
    yaml_files = sorted(path for directory in sensor_dirs for path in directory.glob("*.yaml"))
    assert len(yaml_files) == 51

    counts: dict[MeasurementModelKind, int] = {
        MeasurementModelKind.POLAR_RANGE_BEARING: 0,
        MeasurementModelKind.BEARING_ONLY: 0,
        MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION: 0,
    }
    for path in yaml_files:
        loader = SensorLoader(path.parent)
        definition = loader.load_definition(path)
        model = definition.measurement_model
        assert model is not None, f"{path} missing measurement_model"
        assert model.kind is not MeasurementModelKind.EXACT_NOISE_FREE
        assert model.provenance.citation
        assert model.provenance.model_basis
        assert model.provenance.assumptions
        assert definition.min_range_m >= model.operating_envelope.min_range_m
        assert definition.max_range_m <= model.operating_envelope.max_range_m
        counts[model.kind] += 1

    assert counts[MeasurementModelKind.POLAR_RANGE_BEARING] == 44
    assert counts[MeasurementModelKind.BEARING_ONLY] == 7
    assert counts[MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION] == 0


def test_sensor_loader_rejects_yaml_without_measurement_model(tmp_path: Path) -> None:
    """Catalog loading fails closed when measurement_model is absent."""
    yaml_file = tmp_path / "missing_model.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "sensor_id: missing_model",
                "sensor_type: RADAR",
                "display_name: Missing Model Radar",
                "max_range_m: 10000.0",
                "detection_threshold: 10.0",
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must declare a sourced measurement_model"):
        SensorLoader(tmp_path).load_definition(yaml_file)


def test_sensor_loader_rejects_exact_noise_free_in_catalog_yaml(tmp_path: Path) -> None:
    """Catalog YAMLs cannot claim exact_noise_free."""
    yaml_file = tmp_path / "exact_bad.yaml"
    yaml_file.write_text(
        "\n".join(
            [
                "sensor_id: exact_bad",
                "sensor_type: RADAR",
                "display_name: Exact Bad Radar",
                "max_range_m: 10000.0",
                "detection_threshold: 10.0",
                "measurement_model:",
                "  kind: exact_noise_free",
                "  operating_envelope:",
                "    min_range_m: 0.0",
                "    max_range_m: 10000.0",
                "    range_basis: slant_3d",
                "  provenance:",
                "    source_tier: tier_2",
                "    citation: Bogus exact catalog",
                "    model_basis: Should fail closed",
                "    assumptions: Disallowed in catalog",
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cannot declare exact_noise_free"):
        SensorLoader(tmp_path).load_definition(yaml_file)


def test_sensor_definition_rejects_passive_sensor_claiming_polar_range_bearing() -> None:
    """Passive ESM/PASSIVE_SONAR sensors cannot claim direct range measurement."""
    for sensor_type in ("ESM", "PASSIVE_SONAR"):
        with pytest.raises(ValidationError, match="cannot declare polar_range_bearing"):
            SensorDefinition(
                sensor_id=f"bad_{sensor_type.lower()}",
                sensor_type=sensor_type,
                display_name="Invalid Passive Ranged",
                max_range_m=50_000.0,
                detection_threshold=5.0,
                measurement_model=_polar_model(max_range_m=50_000.0),
            )


def test_sensor_definition_rejects_range_outside_operating_envelope() -> None:
    """SensorDefinition min/max range must stay inside operating_envelope."""
    with pytest.raises(ValidationError, match="exceeds measurement_model operating_envelope"):
        SensorDefinition(
            sensor_id="oversized_radar",
            sensor_type="RADAR",
            display_name="Oversized Radar",
            max_range_m=150_000.0,
            detection_threshold=10.0,
            measurement_model=_polar_model(max_range_m=100_000.0),
        )
    with pytest.raises(ValidationError, match="is below measurement_model operating_envelope"):
        SensorDefinition(
            sensor_id="undersized_min_radar",
            sensor_type="RADAR",
            display_name="Undersized Min Radar",
            min_range_m=50.0,
            max_range_m=50_000.0,
            detection_threshold=10.0,
            measurement_model=_polar_model(min_range_m=500.0, max_range_m=50_000.0),
        )


def test_sensor_measurement_model_rejects_invalid_correlation_and_extra_fields() -> None:
    """Invalid correlation bounds and unknown fields fail closed."""
    for bad_rho in (-1.0, 1.0, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            _polar_model(range_bearing_correlation=bad_rho)
    with pytest.raises(ValidationError):
        PolarRangeBearingMeasurementModel(
            kind=MeasurementModelKind.POLAR_RANGE_BEARING,
            range_sigma_floor_m=10.0,
            range_sigma_fraction=0.0,
            bearing_sigma_deg=0.5,
            operating_envelope=MeasurementOperatingEnvelope(
                min_range_m=0.0,
                max_range_m=10_000.0,
                range_basis="slant_3d",
            ),
            provenance=_provenance(),
            unknown_field=123,  # type: ignore[call-arg]
        )


# ---------------------------------------------------------------------------
# 2. Polar-to-ENU UCM covariance mathematics, correlation, rotation, PSD
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bearing_deg", (0.0, 30.0, 45.0, 90.0, 135.0, 215.0, 315.0))
def test_narrow_angle_ucm_matches_linearized_jacobian_and_rotates_anisotropically(
    bearing_deg: float,
) -> None:
    """In the narrow-bearing regime, UCM matches J diag(sigma_r^2, sigma_theta^2) J^T."""
    model = _polar_model(
        range_sigma_floor_m=15.0,
        range_sigma_fraction=0.001,
        bearing_sigma_deg=0.1,
    )
    r = 25_000.0
    converted = convert_polar_measurement_to_enu(
        observer_position=Position(1_000.0, -2_000.0, 0.0),
        slant_range_m=r,
        horizontal_range_m=r,
        bearing_deg=bearing_deg,
        measurement_model=model,
        sensor_id="test_fcr",
    )
    sigma_r = math.hypot(15.0, 0.001 * r)
    sigma_theta_rad = math.radians(0.1)
    jac = _jacobian_covariance(r, bearing_deg, sigma_r, sigma_theta_rad)
    ucm = np.asarray(converted.measurement_covariance_m2, dtype=np.float64)

    np.testing.assert_allclose(ucm, jac, rtol=1e-4, atol=1e-6)
    # Eigenvalues are invariant under bearing rotation
    eig_ucm = np.sort(np.linalg.eigvalsh(ucm))
    eig_jac = np.sort(np.linalg.eigvalsh(jac))
    np.testing.assert_allclose(eig_ucm, eig_jac, rtol=1e-4, atol=1e-6)
    assert eig_ucm[0] > 0.0
    # At oblique bearings (30, 45, 135, 215, 315), off-diagonal term must be non-zero
    if bearing_deg not in {0.0, 90.0}:
        assert abs(ucm[0, 1]) > 1.0


@pytest.mark.parametrize(
    ("bearing_sigma_deg", "rho"),
    (
        (15.0, 0.0),
        (25.0, 0.0),
        (15.0, 0.6),
        (15.0, -0.6),
    ),
)
def test_wide_angle_and_correlated_ucm_matches_monte_carlo_and_beats_linearization(
    bearing_sigma_deg: float,
    rho: float,
) -> None:
    """Exact correlated UCM matches empirical polar-to-ENU distribution at wide angles."""
    r = 5_000.0
    bearing_deg = 37.0
    sigma_r = 200.0
    sigma_theta_rad = math.radians(bearing_sigma_deg)
    model = _polar_model(
        range_sigma_floor_m=sigma_r,
        range_sigma_fraction=0.0,
        bearing_sigma_deg=bearing_sigma_deg,
        range_bearing_correlation=rho,
    )
    converted = convert_polar_measurement_to_enu(
        observer_position=Position(0.0, 0.0, 0.0),
        slant_range_m=r,
        horizontal_range_m=r,
        bearing_deg=bearing_deg,
        measurement_model=model,
        sensor_id="wide_sensor",
    )
    ucm = np.asarray(converted.measurement_covariance_m2, dtype=np.float64)
    jac = _jacobian_covariance(r, bearing_deg, sigma_r, sigma_theta_rad, rho)

    rng = np.random.Generator(np.random.PCG64(131_001))
    n_samples = 200_000
    cov_polar = np.array(
        [
            [sigma_r * sigma_r, rho * sigma_r * sigma_theta_rad],
            [rho * sigma_r * sigma_theta_rad, sigma_theta_rad * sigma_theta_rad],
        ],
        dtype=np.float64,
    )
    noise = rng.multivariate_normal([0.0, 0.0], cov_polar, size=n_samples)
    r_meas = r + noise[:, 0]
    th_meas = math.radians(bearing_deg) + noise[:, 1]
    e_meas = r_meas * np.sin(th_meas)
    n_meas = r_meas * np.cos(th_meas)
    # Exact debiased UCM mean: lambda_1 = exp(-sigma_theta^2 / 2)
    lambda_1 = math.exp(-0.5 * sigma_theta_rad * sigma_theta_rad)
    # Under UCM, debiased coordinates are (e_meas / lambda_1, n_meas / lambda_1);
    # the centered error covariance about truth matches _ucm_enu_covariance.
    debiased_e = e_meas / lambda_1 - r * math.sin(math.radians(bearing_deg))
    debiased_n = n_meas / lambda_1 - r * math.cos(math.radians(bearing_deg))
    # Note: for rho != 0, E[r_meas sin(th_meas)] has an additional O(rho * sigma_r * sigma_theta) mean term;
    # sample covariance around the sample mean matches the exact variance of the converted measurement.
    emp_cov = np.cov(np.vstack([e_meas / lambda_1, n_meas / lambda_1]))

    rel_err_ucm = np.linalg.norm(ucm - emp_cov, ord="fro") / np.linalg.norm(emp_cov, ord="fro")
    rel_err_jac = np.linalg.norm(jac - emp_cov, ord="fro") / np.linalg.norm(emp_cov, ord="fro")
    assert rel_err_ucm < 0.02
    assert rel_err_ucm < rel_err_jac
    assert np.min(np.linalg.eigvalsh(ucm)) > 0.0
    assert np.isfinite(debiased_e).all() and np.isfinite(debiased_n).all()


@pytest.mark.parametrize("rho", (-0.99, 0.0, 0.99))
@pytest.mark.parametrize("bearing_sigma_deg", (0.01, 5.0, 35.0))
def test_ucm_covariance_is_strictly_finite_symmetric_psd_across_extremes(
    rho: float,
    bearing_sigma_deg: float,
) -> None:
    """Every converted polar covariance is finite, symmetric, and PSD."""
    model = _polar_model(
        range_sigma_floor_m=10.0,
        range_sigma_fraction=0.05,
        bearing_sigma_deg=bearing_sigma_deg,
        range_bearing_correlation=rho,
        max_range_m=500_000.0,
    )
    for r in (0.0, 0.5, 50.0, 10_000.0, 400_000.0):
        converted = convert_polar_measurement_to_enu(
            observer_position=Position(0.0, 0.0, 0.0),
            slant_range_m=r,
            horizontal_range_m=r,
            bearing_deg=63.0,
            measurement_model=model,
            sensor_id="extreme_sensor",
        )
        cov = np.asarray(converted.measurement_covariance_m2, dtype=np.float64)
        assert np.all(np.isfinite(cov))
        np.testing.assert_allclose(cov, cov.T, rtol=1e-12, atol=1e-12)
        assert float(np.min(np.linalg.eigvalsh(cov))) >= -1e-10


# ---------------------------------------------------------------------------
# 3. Zero-range, exact noise-free, bearing-only, and unsupported models
# ---------------------------------------------------------------------------


def test_zero_range_uses_azimuth_averaged_isotropic_covariance_without_1m_fudge() -> None:
    """Coincident observer/target uses exact 0.5 * sigma_r^2 * I_2 independent of bearing."""
    model = _polar_model(
        range_sigma_floor_m=0.25,  # Sub-meter floor proves zero hidden 1 m fudge
        range_sigma_fraction=0.05,
        bearing_sigma_deg=5.0,
        range_basis="horizontal_enu",
    )
    c0 = convert_polar_measurement_to_enu(
        observer_position=Position(100.0, 200.0, 0.0),
        slant_range_m=0.0,
        horizontal_range_m=0.0,
        bearing_deg=0.0,
        measurement_model=model,
        sensor_id="submeter_lrf",
    )
    c1 = convert_polar_measurement_to_enu(
        observer_position=Position(100.0, 200.0, 0.0),
        slant_range_m=0.0,
        horizontal_range_m=0.0,
        bearing_deg=137.5,
        measurement_model=model,
        sensor_id="submeter_lrf",
    )
    expected_var = 0.5 * (0.25 ** 2)
    assert c0.zero_range_isotropic is True
    assert c0.conversion_method == "zero_range_azimuth_averaged"
    assert c0.measurement_covariance_m2 == c1.measurement_covariance_m2
    np.testing.assert_allclose(
        np.asarray(c0.measurement_covariance_m2, dtype=np.float64),
        np.array([[expected_var, 0.0], [0.0, expected_var]], dtype=np.float64),
        rtol=1e-12,
        atol=1e-12,
    )
    assert math.sqrt(c0.trace_m2) == pytest.approx(0.25)  # Strictly < 1.0 m!


def test_exact_noise_free_model_and_singular_kalman_update() -> None:
    """Exact noise-free observations carry zero covariance and update cleanly via pseudoinverse."""
    model = _exact_model()
    c1 = convert_polar_measurement_to_enu(
        observer_position=Position(0.0, 0.0, 0.0),
        slant_range_m=1_000.0,
        horizontal_range_m=1_000.0,
        bearing_deg=90.0,
        measurement_model=model,
        sensor_id="exact_sensor",
    )
    assert c1.measurement_covariance_m2 == ((0.0, 0.0), (0.0, 0.0))
    assert c1.trace_m2 == 0.0
    assert c1.conversion_method == "exact_noise_free_zero_covariance"

    estimator = StateEstimator(rng=np.random.Generator(np.random.PCG64(131_002)))
    ci = ContactInfo(ContactLevel.DETECTED, None, None, None, 1.0)
    track = estimator.create_track(
        "fow-track-0001",
        "blue",
        np.array([c1.easting_m, c1.northing_m]),
        np.asarray(c1.measurement_covariance_m2),
        ci,
        time=0.0,
    )
    assert track.position_uncertainty == 0.0

    # Repeated consistent exact observation at dt=0 succeeds cleanly without LinAlgError
    accepted_same = estimator.update(
        track,
        np.array([1_000.0, 0.0]),
        np.zeros((2, 2)),
        time=0.0,
    )
    assert accepted_same is True
    assert track.hits == 2
    assert track.position_uncertainty == 0.0

    # Conflicting exact observation at dt=0 is rejected by nullspace gating
    accepted_conflict = estimator.update(
        track,
        np.array([1_005.0, 0.0]),
        np.zeros((2, 2)),
        time=0.0,
    )
    assert accepted_conflict is False

    # With gating disabled, conflicting zero-variance constraint fails closed
    ungated = StateEstimator(
        rng=np.random.Generator(np.random.PCG64(131_003)),
        config=EstimationConfig(enable_gating=False),
    )
    with pytest.raises(ValueError, match="contradicts zero-variance track subspace"):
        ungated.update(track, np.array([1_005.0, 0.0]), np.zeros((2, 2)), time=0.0)

    # At dt > 0, process noise opens innovation covariance; exact update locks position & infers velocity
    estimator.predict(track, dt=10.0)
    accepted_later = estimator.update(
        track,
        np.array([1_100.0, 50.0]),
        np.zeros((2, 2)),
        time=10.0,
    )
    assert accepted_later is True
    np.testing.assert_allclose(track.state.position, [1_100.0, 50.0], atol=1e-9)
    assert track.state.velocity[0] > 5.0
    assert track.state.velocity[1] > 2.0
    assert track.position_uncertainty == pytest.approx(0.0, abs=1e-9)
    assert float(np.min(np.linalg.eigvalsh(track.state.covariance))) >= -1e-10


def test_bearing_only_lob_model_leaks_zero_true_range_and_triangulates() -> None:
    """Passive bearing-only observations never leak true range and triangulate cleanly."""
    model = _bearing_only_model(bearing_sigma_deg=2.0, min_range_m=0.0, max_range_m=200_000.0)
    observer = Position(0.0, 0.0, 0.0)

    # Identical bearing with wildly different true ranges produces IDENTICAL mean & covariance
    obs_near = convert_polar_measurement_to_enu(
        observer_position=observer,
        slant_range_m=10_000.0,
        horizontal_range_m=10_000.0,
        bearing_deg=45.0,
        measurement_model=model,
        sensor_id="esm_suite",
    )
    obs_far = convert_polar_measurement_to_enu(
        observer_position=observer,
        slant_range_m=175_000.0,
        horizontal_range_m=175_000.0,
        bearing_deg=45.0,
        measurement_model=model,
        sensor_id="esm_suite",
    )
    assert obs_near.easting_m == obs_far.easting_m
    assert obs_near.northing_m == obs_far.northing_m
    assert obs_near.measurement_covariance_m2 == obs_far.measurement_covariance_m2
    assert obs_near.conversion_method == "bearing_only_uniform_envelope_lob"

    # Strongly elongated along the 45-degree bearing ray (major eigenvalue >> minor eigenvalue)
    cov = np.asarray(obs_near.measurement_covariance_m2, dtype=np.float64)
    eigvals = np.sort(np.linalg.eigvalsh(cov))
    assert eigvals[1] / eigvals[0] > 100.0

    # Two cross-bearing passive observers triangulate a target at (30_000, 40_000) cleanly
    true_target = np.array([30_000.0, 40_000.0])
    obs_a = Position(0.0, 0.0, 0.0)
    obs_b = Position(80_000.0, 0.0, 0.0)
    bearing_a = math.degrees(math.atan2(true_target[0] - obs_a.easting, true_target[1] - obs_a.northing)) % 360.0
    bearing_b = math.degrees(math.atan2(true_target[0] - obs_b.easting, true_target[1] - obs_b.northing)) % 360.0
    lob_a = convert_polar_measurement_to_enu(
        observer_position=obs_a,
        slant_range_m=float(np.hypot(*(true_target - [obs_a.easting, obs_a.northing]))),
        horizontal_range_m=float(np.hypot(*(true_target - [obs_a.easting, obs_a.northing]))),
        bearing_deg=bearing_a,
        measurement_model=model,
        sensor_id="esm_a",
    )
    lob_b = convert_polar_measurement_to_enu(
        observer_position=obs_b,
        slant_range_m=float(np.hypot(*(true_target - [obs_b.easting, obs_b.northing]))),
        horizontal_range_m=float(np.hypot(*(true_target - [obs_b.easting, obs_b.northing]))),
        bearing_deg=bearing_b,
        measurement_model=model,
        sensor_id="esm_b",
    )
    estimator = StateEstimator(rng=np.random.Generator(np.random.PCG64(131_004)))
    ci = ContactInfo(ContactLevel.DETECTED, None, None, None, 0.5)
    track = estimator.create_track(
        "fow-track-0001",
        "blue",
        np.array([lob_a.easting_m, lob_a.northing_m]),
        np.asarray(lob_a.measurement_covariance_m2),
        ci,
        time=0.0,
    )
    single_unc = track.position_uncertainty
    accepted = estimator.update(
        track,
        np.array([lob_b.easting_m, lob_b.northing_m]),
        np.asarray(lob_b.measurement_covariance_m2),
        time=0.0,
    )
    assert accepted is True
    assert track.position_uncertainty < single_unc * 0.15
    assert np.linalg.norm(track.state.position - true_target) < 5_000.0


def test_ranged_sensor_outranks_bearing_only_in_canonical_representative_selection() -> None:
    """Same-epoch group containing both a ranged sensor and bearing-only sensor picks ranged."""
    ranged_model = _polar_model(
        range_sigma_floor_m=150.0,
        range_sigma_fraction=0.02,
        bearing_sigma_deg=2.0,
        max_range_m=50_000.0,
    )
    # Give bearing-only a very small max_range_m so its trace is artificially tiny —
    # ranged sensor must STILL win representative rank because rank tier 0 < tier 1!
    lob_model = _bearing_only_model(
        bearing_sigma_deg=0.1,
        min_range_m=0.0,
        max_range_m=500.0,
    )
    ranged = SensorFusionCandidate(
        identity=FOWDecisionIdentity(
            engine_tick=1,
            reporting_side="blue",
            observer_unit_id="obs-radar",
            source_equipment_index=0,
            sensor_id="radar-1",
            modeled_role="local_fire_control",
            target_kind=FOWTargetKind.UNIT,
            target_id="red-1",
        ),
        detection=DetectionResult(True, 0.9, 15.0, 200.0, SensorType.RADAR, 90.0, horizontal_range_m=200.0),
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.8),
        observer_position=Position(0.0, 0.0, 0.0),
        observation_time_s=5.0,
        measurement_model=ranged_model,
    )
    passive = SensorFusionCandidate(
        identity=FOWDecisionIdentity(
            engine_tick=1,
            reporting_side="blue",
            observer_unit_id="obs-esm",
            source_equipment_index=1,
            sensor_id="esm-1",
            modeled_role="electronic_support",
            target_kind=FOWTargetKind.UNIT,
            target_id="red-1",
        ),
        detection=DetectionResult(True, 0.95, 20.0, 200.0, SensorType.ESM, 90.0, horizontal_range_m=200.0),
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.8),
        observer_position=Position(0.0, 0.0, 0.0),
        observation_time_s=5.0,
        measurement_model=lob_model,
    )
    for order in ((passive, ranged), (ranged, passive)):
        rng = np.random.Generator(np.random.PCG64(131_005))
        engine = IntelFusionEngine(state_estimator=StateEstimator(rng=rng), rng=rng)
        outcome = engine.submit_sensor_detection_batch_with_outcome(order)
        track = engine.get_tracks("blue")[outcome.track_id]
        assert track.covariance_provenance is not None
        assert track.covariance_provenance.sensor_id == "radar-1"
        assert track.covariance_provenance.model_kind is MeasurementModelKind.POLAR_RANGE_BEARING


def test_missing_or_unsupported_measurement_model_fails_closed_before_mutation() -> None:
    """Missing, unsupported, or out-of-envelope models reject atomically without mutating state."""
    for bad_model, exc_type in (
        (None, UnsupportedSensorCovarianceError),
        (_unsupported_model(), UnsupportedSensorCovarianceError),
        (_polar_model(max_range_m=500.0), ValueError),
    ):
        rng = np.random.Generator(np.random.PCG64(131_006))
        engine = IntelFusionEngine(state_estimator=StateEstimator(rng=rng), rng=rng)
        before = engine.get_state()
        candidate = SensorFusionCandidate(
            identity=FOWDecisionIdentity(
                engine_tick=1,
                reporting_side="blue",
                observer_unit_id="obs-1",
                source_equipment_index=0,
                sensor_id="bad-sensor",
                modeled_role="local_fire_control",
                target_kind=FOWTargetKind.UNIT,
                target_id="red-1",
            ),
            detection=DetectionResult(True, 0.9, 15.0, 1_000.0, SensorType.RADAR, 90.0, horizontal_range_m=1_000.0),
            contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.8),
            observer_position=Position(0.0, 0.0, 0.0),
            observation_time_s=5.0,
            measurement_model=bad_model,
        )
        with pytest.raises(exc_type):
            engine.submit_sensor_detection_batch_with_outcome((candidate,))
        assert engine.get_state() == before


def test_psd_validator_and_provenance_roundtrip_reject_tamper() -> None:
    """validate_psd_covariance_2x2 and TrackCovarianceProvenance fail closed on invalid matrices."""
    with pytest.raises(ValueError, match="negative diagonal"):
        validate_psd_covariance_2x2(((-1.0, 0.0), (0.0, 1.0)), label="R")
    with pytest.raises(ValueError, match="symmetric"):
        validate_psd_covariance_2x2(((10.0, 2.0), (1.0, 10.0)), label="R")
    with pytest.raises(ValueError, match="positive semidefinite"):
        validate_psd_covariance_2x2(((1.0, 5.0), (5.0, 1.0)), label="R")

    converted = convert_polar_measurement_to_enu(
        observer_position=Position(0.0, 0.0, 0.0),
        slant_range_m=1_000.0,
        horizontal_range_m=1_000.0,
        bearing_deg=45.0,
        measurement_model=_polar_model(),
        sensor_id="apg68_radar",
    )
    prov = TrackCovarianceProvenance.from_converted(
        converted,
        last_prediction_dt_s=5.0,
        process_noise_std_mps2=5.0,
    )
    state = prov.to_state()
    assert TrackCovarianceProvenance.from_state(state) == prov

    bad_state = dict(state)
    bad_state["measurement_covariance_m2"] = [[1.0, 10.0], [10.0, 1.0]]
    with pytest.raises(ValueError, match="positive semidefinite"):
        TrackCovarianceProvenance.from_state(bad_state)


def test_exact_noise_free_flows_through_intel_fusion_batch_and_fow_accumulator() -> None:
    """Exact zero-variance candidates flow cleanly through IntelFusionEngine and _FOWFusionAccumulator."""
    from stochastic_warfare.core.indexed_rng import encode_fow_decision
    from stochastic_warfare.detection.fog_of_war import _FOWFusionAccumulator

    exact_model = _exact_model()
    candidate = SensorFusionCandidate(
        identity=FOWDecisionIdentity(
            engine_tick=1,
            reporting_side="blue",
            observer_unit_id="obs-exact",
            source_equipment_index=0,
            sensor_id="exact-test-sensor",
            modeled_role="local_fire_control",
            target_kind=FOWTargetKind.UNIT,
            target_id="red-exact",
        ),
        detection=DetectionResult(True, 1.0, 50.0, 500.0, SensorType.RADAR, 90.0, horizontal_range_m=500.0),
        contact_info=ContactInfo(ContactLevel.IDENTIFIED, None, None, None, 1.0),
        observer_position=Position(0.0, 0.0, 0.0),
        observation_time_s=0.0,
        measurement_model=exact_model,
    )
    rng = np.random.Generator(np.random.PCG64(131_007))
    engine = IntelFusionEngine(state_estimator=StateEstimator(rng=rng), rng=rng)
    preimage = encode_fow_decision(candidate.identity)
    validated = engine._validate_prevalidated_fow_candidate(candidate, decision_preimage=preimage)
    assert validated.effective_variance_m2 == 0.0
    assert validated.representative_rank == (0, 0.0, 0.0)
    acc = _FOWFusionAccumulator.from_candidate(validated, candidate, preimage)
    assert acc.representative_key == ((0, 0.0, 0.0), preimage)

    outcome = engine.submit_sensor_detection_batch_with_outcome((candidate,))
    track = engine.get_tracks("blue")[outcome.track_id]
    assert track.position_uncertainty == 0.0
    assert track.covariance_provenance is not None
    assert track.covariance_provenance.model_kind is MeasurementModelKind.EXACT_NOISE_FREE
    assert track.covariance_provenance.conversion_method == "exact_noise_free_zero_covariance"
    assert track.covariance_provenance.measurement_covariance_m2 == ((0.0, 0.0), (0.0, 0.0))

    # Later observation at dt=5s locks exact position and infers velocity cleanly
    later = SensorFusionCandidate(
        identity=FOWDecisionIdentity(
            engine_tick=2,
            reporting_side="blue",
            observer_unit_id="obs-exact",
            source_equipment_index=0,
            sensor_id="exact-test-sensor",
            modeled_role="local_fire_control",
            target_kind=FOWTargetKind.UNIT,
            target_id="red-exact",
        ),
        detection=DetectionResult(True, 1.0, 50.0, 600.0, SensorType.RADAR, 90.0, horizontal_range_m=600.0),
        contact_info=ContactInfo(ContactLevel.IDENTIFIED, None, None, None, 1.0),
        observer_position=Position(0.0, 0.0, 0.0),
        observation_time_s=5.0,
        measurement_model=exact_model,
    )
    later_outcome = engine.submit_sensor_detection_batch_with_outcome((later,), contact_id=outcome.track_id)
    assert later_outcome.track_id == outcome.track_id
    assert later_outcome.updates == 1
    updated = engine.get_tracks("blue")[later_outcome.track_id]
    np.testing.assert_allclose(updated.state.position, [600.0, 0.0], atol=1e-9)
    assert updated.state.velocity[0] > 10.0
    assert updated.covariance_provenance is not None
    assert updated.covariance_provenance.last_prediction_dt_s == 5.0
