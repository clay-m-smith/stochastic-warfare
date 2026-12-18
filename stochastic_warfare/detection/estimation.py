"""Kalman-filter state estimation and sourced polar-to-ENU measurement covariance.

Each side maintains a :class:`Track` per observed contact with a 4-state
(x, y, vx, vy) Kalman filter in ENU meters / m/s.  The prediction step grows
uncertainty using white-noise acceleration process covariance; the update step
fuses measurements using the Joseph-stabilized covariance form and an exact
Moore-Penrose pseudoinverse constrained update for zero-noise / singular
subspaces (Kailath, Sayed & Hassibi 2000; Simon 2006; Bar-Shalom et al. 2001).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Any, NamedTuple

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.detection.sensors import (
    BearingOnlyMeasurementModel,
    ExactNoiseFreeMeasurementModel,
    MeasurementModelKind,
    MeasurementSourceTier,
    PolarRangeBearingMeasurementModel,
    SensorMeasurementModel,
    UnsupportedPositionalMeasurementModel,
)

logger = get_logger(__name__)

# Pre-allocated constant matrices for Kalman filter
_H = np.array([[1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float64)
_EYE4 = np.eye(4, dtype=np.float64)
_SYMMETRY_RTOL = 1e-12
_SYMMETRY_ATOL = 1e-9
_PSD_RELATIVE_TOLERANCE = 1e-10
_RANK_RELATIVE_TOLERANCE = 1e-12
_EXACT_INNOVATION_TOLERANCE = 1e-9
_SQRT_12 = math.sqrt(12.0)

_VALID_CONVERSION_METHODS = frozenset(
    {
        "ucm_polar_to_enu",
        "zero_range_azimuth_averaged",
        "bearing_only_uniform_envelope_lob",
        "exact_noise_free_zero_covariance",
    }
)
_PROVENANCE_STATE_KEYS = frozenset(
    {
        "sensor_id",
        "model_kind",
        "conversion_method",
        "source_tier",
        "citation",
        "model_basis",
        "range_sigma_m",
        "bearing_sigma_deg",
        "range_bearing_correlation",
        "measurement_covariance_m2",
        "last_prediction_dt_s",
        "process_noise_std_mps2",
    }
)


class UnsupportedSensorCovarianceError(ValueError):
    """Raised when a sensor lacks a supported positional measurement covariance model."""


def _strict_finite_scalar(
    value: Any,
    label: str,
    *,
    non_negative: bool = False,
    positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{label} must be a finite number")
    if positive and normalized <= 0.0:
        raise ValueError(f"{label} must be positive")
    if non_negative and normalized < 0.0:
        raise ValueError(f"{label} must be non-negative")
    return normalized


def _strict_trimmed_text(value: Any, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty trimmed string")
    return value


def _closed_form_sym2x2_eigh(
    a: float,
    b: float,
    d: float,
) -> tuple[float, float, tuple[float, float], tuple[float, float]]:
    """Return exact deterministic eigenvalues (lam1 >= lam2) and eigenvectors of [[a, b], [b, d]]."""
    if b == 0.0:
        if a >= d:
            return a, d, (1.0, 0.0), (0.0, 1.0)
        return d, a, (0.0, 1.0), (-1.0, 0.0)
    trace = a + d
    diff = a - d
    disc = math.hypot(diff, 2.0 * b)
    lam1 = 0.5 * (trace + disc)
    lam2 = 0.5 * (trace - disc)
    # Reduce catastrophic cancellation in the smaller eigenvalue when both are same sign.
    if lam1 > 0.0:
        det = a * d - b * b
        if det >= 0.0:
            lam2 = det / lam1
    if diff >= 0.0:
        vx = lam1 - d
        vy = b
    else:
        vx = b
        vy = lam1 - a
    norm = math.hypot(vx, vy)
    if norm == 0.0:  # pragma: no cover - b != 0 implies disc > 0
        u1 = (1.0, 0.0)
    else:
        u1 = (vx / norm, vy / norm)
    u2 = (-u1[1], u1[0])
    return lam1, lam2, u1, u2


def validate_psd_covariance_2x2(
    matrix: np.ndarray | tuple[tuple[float, float], tuple[float, float]] | list[list[float]],
    *,
    label: str = "measurement covariance",
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Validate that a 2x2 matrix is finite, symmetric, and positive semidefinite."""
    arr = np.asarray(matrix, dtype=np.float64)
    if arr.shape != (2, 2):
        raise ValueError(f"{label} must have shape (2, 2)")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{label} must contain only finite numbers")
    if arr[0, 0] < 0.0 or arr[1, 1] < 0.0:
        raise ValueError(f"{label} has a negative diagonal")
    if not np.allclose(arr, arr.T, rtol=_SYMMETRY_RTOL, atol=_SYMMETRY_ATOL):
        raise ValueError(f"{label} must be symmetric")
    a = float(arr[0, 0])
    b = 0.5 * float(arr[0, 1] + arr[1, 0])
    d = float(arr[1, 1])
    _, lam2, _, _ = _closed_form_sym2x2_eigh(a, b, d)
    max_abs = max(1.0, abs(a), abs(b), abs(d))
    if lam2 < -_PSD_RELATIVE_TOLERANCE * max_abs:
        raise ValueError(f"{label} must be positive semidefinite")
    return ((a, b), (b, d))


def validate_psd_covariance_4x4(
    covariance: Any,
    *,
    label: str = "track covariance",
) -> tuple[
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
]:
    """Validate and return an immutable finite symmetric PSD 4x4 covariance matrix."""
    if isinstance(covariance, np.ndarray):
        if covariance.shape != (4, 4):
            raise ValueError(f"{label} must be 4-by-4")
        raw_rows: Any = covariance.tolist()
    else:
        raw_rows = covariance
    if not isinstance(raw_rows, (list, tuple)) or len(raw_rows) != 4:
        raise ValueError(f"{label} must be 4-by-4")
    rows: list[tuple[float, float, float, float]] = []
    for row_index, raw_row in enumerate(raw_rows):
        if not isinstance(raw_row, (list, tuple)) or len(raw_row) != 4:
            raise ValueError(f"{label} must be 4-by-4")
        rows.append(
            (
                _strict_finite_scalar(raw_row[0], f"{label}[{row_index}][0]"),
                _strict_finite_scalar(raw_row[1], f"{label}[{row_index}][1]"),
                _strict_finite_scalar(raw_row[2], f"{label}[{row_index}][2]"),
                _strict_finite_scalar(raw_row[3], f"{label}[{row_index}][3]"),
            )
        )
    arr = np.asarray(rows, dtype=np.float64)
    if np.any(np.diag(arr) < 0.0):
        raise ValueError(f"{label} has a negative diagonal")
    if not np.allclose(arr, arr.T, rtol=_SYMMETRY_RTOL, atol=_SYMMETRY_ATOL):
        raise ValueError(f"{label} is not symmetric")
    symmetric = (arr + arr.T) * 0.5
    eigenvalues = np.linalg.eigvalsh(symmetric)
    tolerance = -_PSD_RELATIVE_TOLERANCE * max(1.0, float(np.max(np.abs(arr))))
    if float(np.min(eigenvalues)) < tolerance:
        raise ValueError(f"{label} is not positive semidefinite")
    return (rows[0], rows[1], rows[2], rows[3])


@dataclass(frozen=True, slots=True, kw_only=True)
class ConvertedPolarMeasurement:
    """Converted ENU position, finite PSD 2x2 covariance, and full error provenance."""

    easting_m: float
    northing_m: float
    measurement_covariance_m2: tuple[tuple[float, float], tuple[float, float]]
    trace_m2: float
    determinant_m4: float
    model_kind: MeasurementModelKind
    sensor_id: str
    range_sigma_m: float
    bearing_sigma_deg: float
    range_bearing_correlation: float
    slant_range_m: float
    horizontal_range_m: float
    bearing_deg: float
    zero_range_isotropic: bool
    conversion_method: str
    source_tier: MeasurementSourceTier
    citation: str
    model_basis: str

    def covariance_array(self) -> np.ndarray:
        """Return a fresh float64 2x2 ndarray view of the validated covariance."""
        return np.array(self.measurement_covariance_m2, dtype=np.float64)


@dataclass(frozen=True, slots=True, kw_only=True)
class TrackCovarianceProvenance:
    """Persisted covariance and prediction provenance for a sensor-backed track."""

    sensor_id: str
    model_kind: MeasurementModelKind
    conversion_method: str
    source_tier: MeasurementSourceTier
    citation: str
    model_basis: str
    range_sigma_m: float
    bearing_sigma_deg: float
    range_bearing_correlation: float
    measurement_covariance_m2: tuple[tuple[float, float], tuple[float, float]]
    last_prediction_dt_s: float
    process_noise_std_mps2: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "sensor_id",
            _strict_trimmed_text(self.sensor_id, "covariance provenance sensor_id"),
        )
        if type(self.model_kind) is not MeasurementModelKind:
            raise ValueError("covariance provenance model_kind must be a MeasurementModelKind")
        if self.model_kind is MeasurementModelKind.UNSUPPORTED_POSITIONAL_FUSION:
            raise ValueError("covariance provenance cannot use unsupported_positional_fusion")
        method = _strict_trimmed_text(
            self.conversion_method,
            "covariance provenance conversion_method",
        )
        if method not in _VALID_CONVERSION_METHODS:
            raise ValueError(f"Unsupported covariance conversion_method {method!r}")
        object.__setattr__(self, "conversion_method", method)
        if type(self.source_tier) is not MeasurementSourceTier:
            raise ValueError("covariance provenance source_tier must be a MeasurementSourceTier")
        object.__setattr__(
            self,
            "citation",
            _strict_trimmed_text(self.citation, "covariance provenance citation"),
        )
        object.__setattr__(
            self,
            "model_basis",
            _strict_trimmed_text(self.model_basis, "covariance provenance model_basis"),
        )
        range_sigma = _strict_finite_scalar(
            self.range_sigma_m,
            "covariance provenance range_sigma_m",
            non_negative=True,
        )
        bearing_sigma = _strict_finite_scalar(
            self.bearing_sigma_deg,
            "covariance provenance bearing_sigma_deg",
            non_negative=True,
        )
        if bearing_sigma > 90.0:
            raise ValueError("covariance provenance bearing_sigma_deg must not exceed 90.0")
        corr = _strict_finite_scalar(
            self.range_bearing_correlation,
            "covariance provenance range_bearing_correlation",
        )
        if not (-1.0 < corr < 1.0):
            raise ValueError("covariance provenance range_bearing_correlation must lie in (-1, 1)")
        cov = validate_psd_covariance_2x2(
            self.measurement_covariance_m2,
            label="covariance provenance measurement_covariance_m2",
        )
        dt_s = _strict_finite_scalar(
            self.last_prediction_dt_s,
            "covariance provenance last_prediction_dt_s",
            non_negative=True,
        )
        process_noise = _strict_finite_scalar(
            self.process_noise_std_mps2,
            "covariance provenance process_noise_std_mps2",
            non_negative=True,
        )
        object.__setattr__(self, "range_sigma_m", range_sigma)
        object.__setattr__(self, "bearing_sigma_deg", bearing_sigma)
        object.__setattr__(self, "range_bearing_correlation", corr)
        object.__setattr__(self, "measurement_covariance_m2", cov)
        object.__setattr__(self, "last_prediction_dt_s", dt_s)
        object.__setattr__(self, "process_noise_std_mps2", process_noise)

    @classmethod
    def from_converted(
        cls,
        converted: ConvertedPolarMeasurement,
        *,
        last_prediction_dt_s: float,
        process_noise_std_mps2: float,
    ) -> TrackCovarianceProvenance:
        """Build persisted track provenance from one converted sensor measurement."""
        return cls(
            sensor_id=converted.sensor_id,
            model_kind=converted.model_kind,
            conversion_method=converted.conversion_method,
            source_tier=converted.source_tier,
            citation=converted.citation,
            model_basis=converted.model_basis,
            range_sigma_m=converted.range_sigma_m,
            bearing_sigma_deg=converted.bearing_sigma_deg,
            range_bearing_correlation=converted.range_bearing_correlation,
            measurement_covariance_m2=converted.measurement_covariance_m2,
            last_prediction_dt_s=last_prediction_dt_s,
            process_noise_std_mps2=process_noise_std_mps2,
        )

    def to_state(self) -> dict[str, Any]:
        """Return canonical JSON-compatible state dictionary."""
        return {
            "sensor_id": self.sensor_id,
            "model_kind": self.model_kind.value,
            "conversion_method": self.conversion_method,
            "source_tier": self.source_tier.value,
            "citation": self.citation,
            "model_basis": self.model_basis,
            "range_sigma_m": self.range_sigma_m,
            "bearing_sigma_deg": self.bearing_sigma_deg,
            "range_bearing_correlation": self.range_bearing_correlation,
            "measurement_covariance_m2": [
                list(self.measurement_covariance_m2[0]),
                list(self.measurement_covariance_m2[1]),
            ],
            "last_prediction_dt_s": self.last_prediction_dt_s,
            "process_noise_std_mps2": self.process_noise_std_mps2,
        }

    @classmethod
    def from_state(cls, raw: Any) -> TrackCovarianceProvenance:
        """Strictly validate and reconstruct provenance from checkpoint state."""
        if not isinstance(raw, dict) or set(raw) != _PROVENANCE_STATE_KEYS:
            raise ValueError(
                f"Track covariance_provenance keys must be exactly {sorted(_PROVENANCE_STATE_KEYS)!r}",
            )
        raw_kind = raw["model_kind"]
        if type(raw_kind) is not str:
            raise ValueError("Track covariance_provenance model_kind must be a string")
        try:
            model_kind = MeasurementModelKind(raw_kind)
        except ValueError as exc:
            raise ValueError(f"Unknown covariance model_kind {raw_kind!r}") from exc
        raw_tier = raw["source_tier"]
        if type(raw_tier) is not str:
            raise ValueError("Track covariance_provenance source_tier must be a string")
        try:
            source_tier = MeasurementSourceTier(raw_tier)
        except ValueError as exc:
            raise ValueError(f"Unknown covariance source_tier {raw_tier!r}") from exc
        raw_cov = raw["measurement_covariance_m2"]
        if (
            not isinstance(raw_cov, list)
            or len(raw_cov) != 2
            or any(not isinstance(row, list) or len(row) != 2 for row in raw_cov)
        ):
            raise ValueError("Track covariance_provenance measurement_covariance_m2 must be 2-by-2")
        cov_tuple = (
            (
                _strict_finite_scalar(raw_cov[0][0], "measurement_covariance_m2[0][0]"),
                _strict_finite_scalar(raw_cov[0][1], "measurement_covariance_m2[0][1]"),
            ),
            (
                _strict_finite_scalar(raw_cov[1][0], "measurement_covariance_m2[1][0]"),
                _strict_finite_scalar(raw_cov[1][1], "measurement_covariance_m2[1][1]"),
            ),
        )
        return cls(
            sensor_id=raw["sensor_id"],
            model_kind=model_kind,
            conversion_method=raw["conversion_method"],
            source_tier=source_tier,
            citation=raw["citation"],
            model_basis=raw["model_basis"],
            range_sigma_m=raw["range_sigma_m"],
            bearing_sigma_deg=raw["bearing_sigma_deg"],
            range_bearing_correlation=raw["range_bearing_correlation"],
            measurement_covariance_m2=cov_tuple,
            last_prediction_dt_s=raw["last_prediction_dt_s"],
            process_noise_std_mps2=raw["process_noise_std_mps2"],
        )


def _ucm_enu_covariance(
    *,
    horizontal_range_m: float,
    bearing_rad: float,
    range_sigma_m: float,
    bearing_sigma_rad: float,
    correlation: float,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """Compute exact UCM polar-to-ENU 2x2 covariance (Longbin 1998; Duan 2004; Bar-Shalom 2001).

    In the rotated (radial, clockwise cross-range) frame:
      C_rr = r^2 * 2*sinh^2(st^2/2) + sr^2 * cosh(st^2) - 2*c^2 * exp(-st^2)
      C_cc = (r^2 + sr^2) * sinh(st^2) + c^2 * (2*exp(-st^2) - 1)
      C_rc = r * c * (2*exp(-st^2) - 1)
    where c = rho * sr * st.  Rotating via orthogonal Q(theta) = [[s, c], [c, -s]]
    produces the exact ENU covariance R = Q C Q^T (strictly PSD for all finite
    r >= 0, sr >= 0, st >= 0, |rho| < 1).
    """
    x = bearing_sigma_rad * bearing_sigma_rad
    c = correlation * range_sigma_m * bearing_sigma_rad
    emx = math.exp(-x)
    half_sinh = math.sinh(0.5 * x)
    cosh_m1 = 2.0 * half_sinh * half_sinh
    cosh_x = 1.0 + cosh_m1
    sinh_x = math.sinh(x)
    r2 = horizontal_range_m * horizontal_range_m
    sr2 = range_sigma_m * range_sigma_m
    c2 = c * c
    factor = 2.0 * emx - 1.0

    c_rr = r2 * cosh_m1 + sr2 * cosh_x - 2.0 * c2 * emx
    c_cc = (r2 + sr2) * sinh_x + c2 * factor
    c_rc = horizontal_range_m * c * factor

    sin_t = math.sin(bearing_rad)
    cos_t = math.cos(bearing_rad)
    # Q = [[sin_t, cos_t], [cos_t, -sin_t]]
    r_ee = sin_t * sin_t * c_rr + 2.0 * sin_t * cos_t * c_rc + cos_t * cos_t * c_cc
    r_nn = cos_t * cos_t * c_rr - 2.0 * sin_t * cos_t * c_rc + sin_t * sin_t * c_cc
    r_en = sin_t * cos_t * (c_rr - c_cc) + (cos_t * cos_t - sin_t * sin_t) * c_rc
    return validate_psd_covariance_2x2(
        ((r_ee, r_en), (r_en, r_nn)),
        label="UCM polar-to-ENU covariance",
    )


def convert_polar_measurement_to_enu(
    *,
    observer_position: Position,
    slant_range_m: float,
    horizontal_range_m: float,
    bearing_deg: float,
    measurement_model: SensorMeasurementModel | None,
    sensor_id: str,
    effective_min_range_m: float | None = None,
    effective_max_range_m: float | None = None,
) -> ConvertedPolarMeasurement:
    """Convert one polar sensor observation into ENU position, PSD covariance, and provenance.

    Fail-closed contract:
    - Missing or ``UNSUPPORTED_POSITIONAL_FUSION`` models raise
      :class:`UnsupportedSensorCovarianceError`.
    - Observations outside the declared operating range envelope reject.
    - ``EXACT_NOISE_FREE`` yields exact zero covariance without any hidden floor.
    - ``POLAR_RANGE_BEARING`` at zero horizontal range uses exact azimuth-averaged
      isotropic covariance ``0.5 * sigma_r^2 * I_2`` (RMS = ``sigma_r``).
    - ``BEARING_ONLY`` uses Blackman & Popoli (1999) uniform-range support over
      ``[min_range_m, max_range_m]``, leaking zero ground-truth range.
    """
    sid = _strict_trimmed_text(sensor_id, "sensor_id")
    if measurement_model is None:
        raise UnsupportedSensorCovarianceError(
            f"Sensor {sid!r} has no declared measurement_model; refusing generic covariance fallback",
        )
    if isinstance(measurement_model, UnsupportedPositionalMeasurementModel):
        raise UnsupportedSensorCovarianceError(
            f"Sensor {sid!r} is classified unsupported for positional fusion: "
            f"{measurement_model.unsupported_reason}",
        )
    if not isinstance(
        measurement_model,
        (
            PolarRangeBearingMeasurementModel,
            BearingOnlyMeasurementModel,
            ExactNoiseFreeMeasurementModel,
        ),
    ):
        raise TypeError(
            f"measurement_model must be a typed SensorMeasurementModel, got {type(measurement_model).__name__}",
        )

    if type(observer_position) is not Position:
        raise TypeError("observer_position must be an exact Position")
    obs_e = _strict_finite_scalar(observer_position.easting, "observer_position.easting")
    obs_n = _strict_finite_scalar(observer_position.northing, "observer_position.northing")
    _strict_finite_scalar(observer_position.altitude, "observer_position.altitude")

    slant_r = _strict_finite_scalar(slant_range_m, "slant_range_m", non_negative=True)
    horiz_r = _strict_finite_scalar(horizontal_range_m, "horizontal_range_m", non_negative=True)
    if horiz_r > slant_r + 1e-9:
        raise ValueError("horizontal_range_m must not exceed slant_range_m")
    bearing = _strict_finite_scalar(bearing_deg, "bearing_deg")
    bearing_rad = math.radians(bearing)

    envelope = measurement_model.operating_envelope
    env_min = envelope.min_range_m
    env_max = envelope.max_range_m
    eff_min = env_min if effective_min_range_m is None else _strict_finite_scalar(
        effective_min_range_m,
        "effective_min_range_m",
        non_negative=True,
    )
    eff_max = env_max if effective_max_range_m is None else _strict_finite_scalar(
        effective_max_range_m,
        "effective_max_range_m",
        positive=True,
    )
    if eff_min < env_min - 1e-9 or eff_max > env_max + 1e-9 or eff_min > eff_max:
        raise ValueError(
            f"Effective range [{eff_min}, {eff_max}] for sensor {sid!r} is outside "
            f"declared operating envelope [{env_min}, {env_max}]",
        )
    if slant_r < env_min - 1e-9 or slant_r > env_max + 1e-9:
        raise ValueError(
            f"Observation slant range {slant_r} m for sensor {sid!r} is outside "
            f"declared operating envelope [{env_min}, {env_max}]",
        )

    prov = measurement_model.provenance
    if isinstance(measurement_model, ExactNoiseFreeMeasurementModel):
        easting = _strict_finite_scalar(obs_e + horiz_r * math.sin(bearing_rad), "converted easting")
        northing = _strict_finite_scalar(obs_n + horiz_r * math.cos(bearing_rad), "converted northing")
        cov = ((0.0, 0.0), (0.0, 0.0))
        return ConvertedPolarMeasurement(
            easting_m=easting,
            northing_m=northing,
            measurement_covariance_m2=cov,
            trace_m2=0.0,
            determinant_m4=0.0,
            model_kind=MeasurementModelKind.EXACT_NOISE_FREE,
            sensor_id=sid,
            range_sigma_m=0.0,
            bearing_sigma_deg=0.0,
            range_bearing_correlation=0.0,
            slant_range_m=slant_r,
            horizontal_range_m=horiz_r,
            bearing_deg=bearing,
            zero_range_isotropic=False,
            conversion_method="exact_noise_free_zero_covariance",
            source_tier=prov.source_tier,
            citation=prov.citation,
            model_basis=prov.model_basis,
        )

    if isinstance(measurement_model, BearingOnlyMeasurementModel):
        if eff_max <= eff_min:
            raise ValueError(
                f"Bearing-only sensor {sid!r} requires effective_max_range_m > effective_min_range_m",
            )
        r_bar = 0.5 * (eff_min + eff_max)
        sigma_r_lob = (eff_max - eff_min) / _SQRT_12
        sigma_theta_rad = math.radians(measurement_model.bearing_sigma_deg)
        # Bearing-only position mean uses only (observer, bearing, envelope midpoint),
        # never leaking ground-truth horizontal_range_m or slant_range_m.
        easting = _strict_finite_scalar(obs_e + r_bar * math.sin(bearing_rad), "LOB easting")
        northing = _strict_finite_scalar(obs_n + r_bar * math.cos(bearing_rad), "LOB northing")
        cov = _ucm_enu_covariance(
            horizontal_range_m=r_bar,
            bearing_rad=bearing_rad,
            range_sigma_m=sigma_r_lob,
            bearing_sigma_rad=sigma_theta_rad,
            correlation=0.0,
        )
        trace_m2 = cov[0][0] + cov[1][1]
        det_m4 = max(0.0, cov[0][0] * cov[1][1] - cov[0][1] * cov[1][0])
        return ConvertedPolarMeasurement(
            easting_m=easting,
            northing_m=northing,
            measurement_covariance_m2=cov,
            trace_m2=trace_m2,
            determinant_m4=det_m4,
            model_kind=MeasurementModelKind.BEARING_ONLY,
            sensor_id=sid,
            range_sigma_m=sigma_r_lob,
            bearing_sigma_deg=measurement_model.bearing_sigma_deg,
            range_bearing_correlation=0.0,
            slant_range_m=slant_r,
            horizontal_range_m=horiz_r,
            bearing_deg=bearing,
            zero_range_isotropic=False,
            conversion_method="bearing_only_uniform_envelope_lob",
            source_tier=prov.source_tier,
            citation=prov.citation,
            model_basis=prov.model_basis,
        )

    # PolarRangeBearingMeasurementModel
    easting = _strict_finite_scalar(obs_e + horiz_r * math.sin(bearing_rad), "converted easting")
    northing = _strict_finite_scalar(obs_n + horiz_r * math.cos(bearing_rad), "converted northing")
    range_for_error = slant_r if envelope.range_basis == "slant_3d" else horiz_r
    sigma_r = math.hypot(
        measurement_model.range_sigma_floor_m,
        measurement_model.range_sigma_fraction * range_for_error,
    )
    sigma_theta_rad = math.radians(measurement_model.bearing_sigma_deg)

    if horiz_r == 0.0:
        # At zero horizontal separation, azimuth is geometrically unidentifiable
        # (atan2(0, 0) == 0 is arbitrary).  Averaging radial error over
        # Theta ~ Uniform[0, 2*pi) yields exact isotropic 0.5 * sigma_r^2 * I_2
        # with trace == sigma_r^2 (RMS == sigma_r).
        iso_var = 0.5 * sigma_r * sigma_r
        cov = validate_psd_covariance_2x2(
            ((iso_var, 0.0), (0.0, iso_var)),
            label="zero-range azimuth-averaged covariance",
        )
        method = "zero_range_azimuth_averaged"
        zero_iso = True
    else:
        cov = _ucm_enu_covariance(
            horizontal_range_m=horiz_r,
            bearing_rad=bearing_rad,
            range_sigma_m=sigma_r,
            bearing_sigma_rad=sigma_theta_rad,
            correlation=measurement_model.range_bearing_correlation,
        )
        method = "ucm_polar_to_enu"
        zero_iso = False

    trace_m2 = cov[0][0] + cov[1][1]
    det_m4 = max(0.0, cov[0][0] * cov[1][1] - cov[0][1] * cov[1][0])
    return ConvertedPolarMeasurement(
        easting_m=easting,
        northing_m=northing,
        measurement_covariance_m2=cov,
        trace_m2=trace_m2,
        determinant_m4=det_m4,
        model_kind=MeasurementModelKind.POLAR_RANGE_BEARING,
        sensor_id=sid,
        range_sigma_m=sigma_r,
        bearing_sigma_deg=measurement_model.bearing_sigma_deg,
        range_bearing_correlation=measurement_model.range_bearing_correlation,
        slant_range_m=slant_r,
        horizontal_range_m=horiz_r,
        bearing_deg=bearing,
        zero_range_isotropic=zero_iso,
        conversion_method=method,
        source_tier=prov.source_tier,
        citation=prov.citation,
        model_basis=prov.model_basis,
    )


def constant_velocity_projection_matrices(
    dt_s: float,
    process_noise_std_mps2: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the shared constant-velocity transition and process covariance."""
    dt_val = _strict_finite_scalar(dt_s, "dt_s", non_negative=True)
    pn_val = _strict_finite_scalar(process_noise_std_mps2, "process_noise_std_mps2", non_negative=True)
    dt2 = dt_val * dt_val
    dt3_over_2 = dt2 * dt_val / 2.0
    dt4_over_4 = dt2 * dt2 / 4.0
    transition = np.array(
        [
            [1.0, 0.0, dt_val, 0.0],
            [0.0, 1.0, 0.0, dt_val],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    process_covariance = (
        pn_val
        * pn_val
        * np.array(
            [
                [dt4_over_4, 0.0, dt3_over_2, 0.0],
                [0.0, dt4_over_4, 0.0, dt3_over_2],
                [dt3_over_2, 0.0, dt2, 0.0],
                [0.0, dt3_over_2, 0.0, dt2],
            ],
            dtype=np.float64,
        )
    )
    return transition, process_covariance

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


class TrackState(NamedTuple):
    """Kalman filter state for a tracked contact."""

    position: np.ndarray  # [x, y]
    velocity: np.ndarray  # [vx, vy]
    covariance: np.ndarray  # 4×4
    last_update_time: float


class TrackStatus(enum.IntEnum):
    TENTATIVE = 0
    CONFIRMED = 1
    COASTING = 2
    STALE = 3
    LOST = 4


# ---------------------------------------------------------------------------
# Track
# ---------------------------------------------------------------------------


class Track:
    """Single tracked contact with Kalman filter state."""

    def __init__(
        self,
        track_id: str,
        side: str,
        contact_info: ContactInfo,
        state: TrackState,
        status: TrackStatus = TrackStatus.TENTATIVE,
        covariance_provenance: TrackCovarianceProvenance | None = None,
    ) -> None:
        if (
            covariance_provenance is not None
            and type(covariance_provenance) is not TrackCovarianceProvenance
        ):
            raise TypeError(
                "covariance_provenance must be a TrackCovarianceProvenance or None",
            )
        self.track_id = track_id
        self.side = side
        self.contact_info = contact_info
        self.state = state
        self.status = status
        self.hits: int = 1
        self.misses: int = 0
        self.covariance_provenance: TrackCovarianceProvenance | None = covariance_provenance

    @property
    def position_uncertainty(self) -> float:
        """RMS position uncertainty from covariance diagonal."""
        px = max(0.0, float(self.state.covariance[0, 0]))
        py = max(0.0, float(self.state.covariance[1, 1]))
        return float(math.sqrt(px + py))

    def get_state(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "side": self.side,
            "contact_info": {
                "level": int(self.contact_info.level),
                "domain_estimate": self.contact_info.domain_estimate,
                "type_estimate": self.contact_info.type_estimate,
                "specific_estimate": self.contact_info.specific_estimate,
                "confidence": self.contact_info.confidence,
            },
            "state": {
                "position": self.state.position.tolist(),
                "velocity": self.state.velocity.tolist(),
                "covariance": self.state.covariance.tolist(),
                "last_update_time": self.state.last_update_time,
            },
            "status": int(self.status),
            "hits": self.hits,
            "misses": self.misses,
            "covariance_provenance": (
                None
                if self.covariance_provenance is None
                else self.covariance_provenance.to_state()
            ),
        }

    def set_state(self, state: dict[str, Any]) -> None:
        self.track_id = state["track_id"]
        self.side = state["side"]
        ci = state["contact_info"]
        self.contact_info = ContactInfo(
            level=ContactLevel(ci["level"]),
            domain_estimate=ci["domain_estimate"],
            type_estimate=ci["type_estimate"],
            specific_estimate=ci["specific_estimate"],
            confidence=ci["confidence"],
        )
        ts = state["state"]
        self.state = TrackState(
            position=np.array(ts["position"], dtype=np.float64),
            velocity=np.array(ts["velocity"], dtype=np.float64),
            covariance=np.array(ts["covariance"], dtype=np.float64),
            last_update_time=ts["last_update_time"],
        )
        self.status = TrackStatus(state["status"])
        self.hits = state["hits"]
        self.misses = state["misses"]
        raw_provenance = state.get("covariance_provenance")
        self.covariance_provenance = (
            None
            if raw_provenance is None
            else TrackCovarianceProvenance.from_state(raw_provenance)
        )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class EstimationConfig(BaseModel):
    """Tunable parameters for the state estimator."""

    process_noise_std: float = 5.0  # m/s² quiescent acceleration noise
    maneuver_process_noise_std: float = 40.0  # m/s² (~4g) confirmed-track maneuver gate envelope
    confirmation_threshold: int = 3  # hits before CONFIRMED
    coast_timeout_s: float = 300.0  # seconds before CONFIRMED → COASTING or TENTATIVE → LOST
    lost_timeout_s: float = 600.0  # seconds before track deleted
    max_covariance_m: float = 10000.0  # max position uncertainty before LOST
    enable_gating: bool = True
    gating_threshold_chi2: float = 9.21  # 99% for 2 DOF


# ---------------------------------------------------------------------------
# State estimator
# ---------------------------------------------------------------------------


class StateEstimator:
    """Kalman-filter state estimator for tracked contacts.

    Parameters
    ----------
    rng:
        A ``numpy.random.Generator`` for process noise.
    config:
        Optional :class:`EstimationConfig`.
    """

    def __init__(
        self,
        rng: np.random.Generator,
        config: EstimationConfig | None = None,
    ) -> None:
        self._rng = rng
        self._config = config or EstimationConfig()
        # Kalman F/Q matrix cache (keyed by dt)
        self._cached_dt: float | None = None
        self._cached_F: np.ndarray | None = None
        self._cached_Q: np.ndarray | None = None

    @property
    def config(self) -> EstimationConfig:
        """Return the validated estimator lifecycle configuration."""
        return self._config

    # ------------------------------------------------------------------
    # Kalman predict
    # ------------------------------------------------------------------

    def predict(self, track: Track, dt: float) -> None:
        """Kalman prediction step — project state forward by *dt* seconds.

        State transition: x_pred = F @ x
        Covariance:       P_pred = F @ P @ F^T + Q

        F and Q matrices are cached when *dt* is unchanged between calls,
        eliminating redundant 4×4 array construction for the common case
        where all tracks share the same tick duration.
        """
        dt_val = _strict_finite_scalar(dt, "prediction dt", non_negative=True)
        if dt_val != self._cached_dt:
            self._cached_F, self._cached_Q = constant_velocity_projection_matrices(
                dt_val,
                self._config.process_noise_std,
            )
            self._cached_dt = dt_val

        F = self._cached_F
        Q = self._cached_Q
        assert F is not None and Q is not None

        x = np.concatenate([track.state.position, track.state.velocity])
        P = track.state.covariance.copy()

        x_pred = F @ x
        P_pred = F @ P @ F.T + Q
        P_pred = (P_pred + P_pred.T) * 0.5

        track.state = TrackState(
            position=x_pred[:2],
            velocity=x_pred[2:],
            covariance=P_pred,
            last_update_time=track.state.last_update_time,
        )

    # ------------------------------------------------------------------
    # Kalman update
    # ------------------------------------------------------------------

    def update(
        self,
        track: Track,
        measurement: np.ndarray,
        measurement_noise: np.ndarray,
        time: float,
        *,
        covariance_provenance: TrackCovarianceProvenance | None = None,
    ) -> bool:
        """Kalman update step — fuse a position measurement.

        ``measurement`` is the observed ``[easting, northing]`` vector in meters.
        ``measurement_noise`` is a finite symmetric PSD 2×2 matrix ``R`` in m².
        When ``S = H P H^T + R`` is singular (for example, genuinely exact /
        noise-free observations with ``R = 0`` at ``dt = 0``), the update checks
        consistency on ``ker(S)`` and computes the exact minimum-mean-square-error
        gain ``K = P H^T S^+`` via the Moore-Penrose pseudoinverse without adding
        a hidden matrix floor (Kailath et al., 2000; Simon, 2006, Sec. 7.5).

        Returns True if measurement was accepted, False if gated out.
        """
        if (
            covariance_provenance is not None
            and type(covariance_provenance) is not TrackCovarianceProvenance
        ):
            raise TypeError(
                "covariance_provenance must be a TrackCovarianceProvenance or None",
            )
        obs_time = _strict_finite_scalar(time, "update time", non_negative=True)
        z = np.asarray(measurement, dtype=np.float64)
        if z.shape != (2,) or not np.all(np.isfinite(z)):
            raise ValueError("measurement must be a finite 2-element ENU position vector")
        validated_R = validate_psd_covariance_2x2(
            measurement_noise,
            label="measurement_noise",
        )
        R = np.array(validated_R, dtype=np.float64)

        x = np.concatenate([track.state.position, track.state.velocity]).astype(np.float64)
        P = np.asarray(track.state.covariance, dtype=np.float64)

        # Innovation
        y = z - _H @ x

        # Innovation covariance (symmetrized)
        S = _H @ P @ _H.T + R
        S = (S + S.T) * 0.5
        a = float(S[0, 0])
        b = float(S[0, 1])
        d = float(S[1, 1])
        if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(d)):
            raise ValueError("innovation covariance S must remain finite")
        lam1, lam2, u1, u2 = _closed_form_sym2x2_eigh(a, b, d)
        max_abs_S = max(1.0, abs(a), abs(b), abs(d))
        if lam2 < -_PSD_RELATIVE_TOLERANCE * max_abs_S:
            raise ValueError("innovation covariance S is not positive semidefinite")

        rank_tol = _RANK_RELATIVE_TOLERANCE * max(1.0, max(lam1, 0.0))
        exact_tol = _EXACT_INNOVATION_TOLERANCE * max(
            1.0,
            float(math.hypot(float(z[0]), float(z[1]))),
            float(math.hypot(float(x[0]), float(x[1]))),
        )
        y0 = float(y[0])
        y1 = float(y[1])

        if lam2 > rank_tol:
            # Full-rank positive-definite case: exact analytic 2x2 inverse.
            det = a * d - b * b
            if det <= 0.0:
                inv_lam1 = 1.0 / lam1
                inv_lam2 = 1.0 / lam2
                S_pinv = np.array(
                    [
                        [
                            inv_lam1 * u1[0] * u1[0] + inv_lam2 * u2[0] * u2[0],
                            inv_lam1 * u1[0] * u1[1] + inv_lam2 * u2[0] * u2[1],
                        ],
                        [
                            inv_lam1 * u1[0] * u1[1] + inv_lam2 * u2[0] * u2[1],
                            inv_lam1 * u1[1] * u1[1] + inv_lam2 * u2[1] * u2[1],
                        ],
                    ],
                    dtype=np.float64,
                )
            else:
                S_pinv = np.array(
                    [[d / det, -b / det], [-b / det, a / det]],
                    dtype=np.float64,
                )
        else:
            # Singular / exact-constraint subspace: check consistency on ker(S).
            S_pinv = np.zeros((2, 2), dtype=np.float64)
            for eigval, uvec in ((lam1, u1), (lam2, u2)):
                proj = uvec[0] * y0 + uvec[1] * y1
                if eigval > rank_tol:
                    inv_e = 1.0 / eigval
                    S_pinv[0, 0] += inv_e * uvec[0] * uvec[0]
                    S_pinv[0, 1] += inv_e * uvec[0] * uvec[1]
                    S_pinv[1, 0] += inv_e * uvec[1] * uvec[0]
                    S_pinv[1, 1] += inv_e * uvec[1] * uvec[1]
                elif abs(proj) > exact_tol:
                    if self._config.enable_gating:
                        logger.debug(
                            "Gated conflicting exact measurement for track %s: |u^T y|=%.3e",
                            track.track_id,
                            abs(proj),
                        )
                        return False
                    raise ValueError(
                        "exact measurement contradicts zero-variance track subspace",
                    )

        # Mahalanobis gating on the invertible innovation subspace
        if self._config.enable_gating:
            d2 = float(y @ S_pinv @ y)
            if d2 > self._config.gating_threshold_chi2:
                # Two-level maneuver-envelope gate for confirmed tracks
                # (Bar-Shalom et al. 2001 §11.2.1; Blackman & Popoli 1999 §4.4):
                # distinguish bounded physical target maneuvers (<= q_man) from
                # uncorrelated multi-kilometer outlier jumps while keeping
                # quiescent single-hit gating and covariance provenance intact.
                dt_man = obs_time - float(track.state.last_update_time)
                q0 = float(self._config.process_noise_std)
                q_man = float(self._config.maneuver_process_noise_std)
                maneuver_accepted = False
                if (
                    track.hits >= self._config.confirmation_threshold
                    and dt_man > 0.0
                    and math.isfinite(q_man)
                    and q_man > q0
                ):
                    delta_pos_var = 0.25 * (q_man * q_man - q0 * q0) * (dt_man**4)
                    am = a + delta_pos_var
                    dm = d + delta_pos_var
                    det_m = am * dm - b * b
                    if det_m > 0.0:
                        d2_man = (dm * y0 * y0 - 2.0 * b * y0 * y1 + am * y1 * y1) / det_m
                        maneuver_accepted = d2_man <= self._config.gating_threshold_chi2
                if not maneuver_accepted:
                    logger.debug(
                        "Gated measurement for track %s: d²=%.1f > threshold=%.1f",
                        track.track_id,
                        d2,
                        self._config.gating_threshold_chi2,
                    )
                    return False

        # Exact LMMSE Kalman gain (equals P H^T S^{-1} when S is nonsingular)
        K = P @ _H.T @ S_pinv

        # Updated state
        x_new = x + K @ y
        # Joseph's stabilized covariance form preserves positive semidefiniteness
        # under floating-point rounding, including when R == 0 or rank(R) == 1.
        residual = _EYE4 - K @ _H
        P_new = residual @ P @ residual.T + K @ R @ K.T
        P_new = (P_new + P_new.T) * 0.5
        for idx in range(4):
            if -1e-15 <= P_new[idx, idx] < 0.0:
                P_new[idx, idx] = 0.0

        track.state = TrackState(
            position=x_new[:2],
            velocity=x_new[2:],
            covariance=P_new,
            last_update_time=obs_time,
        )
        track.hits += 1
        if covariance_provenance is not None:
            track.covariance_provenance = covariance_provenance
        return True

    # ------------------------------------------------------------------
    # Track creation
    # ------------------------------------------------------------------

    def create_track(
        self,
        track_id: str,
        side: str,
        measurement: np.ndarray,
        measurement_noise: np.ndarray,
        contact_info: ContactInfo,
        time: float,
        *,
        covariance_provenance: TrackCovarianceProvenance | None = None,
    ) -> Track:
        """Create a new tentative track from a first measurement."""
        obs_time = _strict_finite_scalar(time, "track creation time", non_negative=True)
        z = np.asarray(measurement, dtype=np.float64)
        if z.shape != (2,) or not np.all(np.isfinite(z)):
            raise ValueError("measurement must be a finite 2-element ENU position vector")
        validated_R = validate_psd_covariance_2x2(
            measurement_noise,
            label="measurement_noise",
        )
        position = z.copy()
        velocity = np.zeros(2, dtype=np.float64)
        covariance = np.zeros((4, 4), dtype=np.float64)
        covariance[:2, :2] = np.array(validated_R, dtype=np.float64)
        covariance[2, 2] = 100.0  # initial velocity uncertainty (m/s)²
        covariance[3, 3] = 100.0

        state = TrackState(
            position=position,
            velocity=velocity,
            covariance=covariance,
            last_update_time=obs_time,
        )

        return Track(
            track_id=track_id,
            side=side,
            contact_info=contact_info,
            state=state,
            status=TrackStatus.TENTATIVE,
            covariance_provenance=covariance_provenance,
        )

    # ------------------------------------------------------------------
    # Track lifecycle management
    # ------------------------------------------------------------------

    def manage_tracks(
        self,
        tracks: dict[str, Track],
        current_time: float,
    ) -> list[str]:
        """Update track statuses and return IDs of tracks to delete.

        - TENTATIVE → CONFIRMED if hits >= threshold
        - TENTATIVE → LOST if unconfirmed time since update > coast_timeout
        - CONFIRMED → COASTING if time since update > coast_timeout
        - COASTING → LOST if time > lost_timeout or covariance too large
        """
        to_delete: list[str] = []
        cfg = self._config

        for tid, track in sorted(tracks.items()):
            dt = current_time - track.state.last_update_time

            # Promotion or tentative-track expiration (Blackman & Popoli 1999 §6.3)
            if track.status == TrackStatus.TENTATIVE:
                if track.hits >= cfg.confirmation_threshold:
                    track.status = TrackStatus.CONFIRMED
                elif dt > cfg.coast_timeout_s:
                    track.status = TrackStatus.LOST

            # Coasting
            if track.status == TrackStatus.CONFIRMED:
                if dt > cfg.coast_timeout_s:
                    track.status = TrackStatus.COASTING

            # Loss
            if track.status == TrackStatus.COASTING:
                if dt > cfg.lost_timeout_s or track.position_uncertainty > cfg.max_covariance_m:
                    track.status = TrackStatus.LOST

            # Delete lost tracks
            if track.status == TrackStatus.LOST:
                to_delete.append(tid)

        return to_delete

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        return {"rng_state": self._rng.bit_generator.state}

    def set_state(self, state: dict[str, Any]) -> None:
        self._rng.bit_generator.state = state["rng_state"]
