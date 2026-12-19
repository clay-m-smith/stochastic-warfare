"""Immutable observer-owned track support for native radar deferrals.

The records in this module deliberately contain only scalar identity, cadence,
and estimator state.  They do not retain live units, tracks, positions, random
generators, or current target truth.  A support owner may therefore stage and
checkpoint them without creating hidden aliases into mutable simulation state.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import struct
from dataclasses import dataclass
from typing import Any

import numpy as np

from stochastic_warfare.detection.cadence import TacticalAttachmentIdentity
from stochastic_warfare.detection.estimation import (
    constant_velocity_projection_matrices,
)
from stochastic_warfare.detection.sensor_roles import SensorModeledRole
from stochastic_warfare.detection.sensors import SensorType

_U64_MAX = (1 << 64) - 1
_SYMMETRY_RTOL = 1e-12
_SYMMETRY_ATOL = 1e-9
_PSD_RELATIVE_TOLERANCE = 1e-10


OBSERVER_TRACK_SUPPORT_RADAR_ROLES = frozenset(
    {
        SensorModeledRole.AIRBORNE_FIRE_CONTROL_RADAR,
        SensorModeledRole.AIRBORNE_GROUND_FIRE_CONTROL_RADAR,
        SensorModeledRole.AIRBORNE_MULTI_DOMAIN_FIRE_CONTROL_RADAR,
        SensorModeledRole.FIRE_CONTROL_RADAR,
        SensorModeledRole.GROUND_AIR_DEFENSE_FIRE_CONTROL_RADAR,
        SensorModeledRole.NAVAL_FIRE_CONTROL_RADAR,
        SensorModeledRole.NAVAL_AIR_DEFENSE_FIRE_CONTROL_RADAR,
    }
)


_SUPPORTED_RADAR_ROLE_VALUES: frozenset[str] = frozenset(
    role.value for role in OBSERVER_TRACK_SUPPORT_RADAR_ROLES
)
_SENSOR_TYPE_NAMES: dict[SensorType, str] = {member: member.name for member in SensorType}
_PACK_21_DOUBLES = struct.Struct("<21d").pack


@functools.lru_cache(maxsize=64)
def _cached_cv_projection_matrices(
    elapsed_s: float,
    process_noise: float,
) -> tuple[np.ndarray, np.ndarray]:
    transition, process_covariance = constant_velocity_projection_matrices(
        elapsed_s,
        process_noise,
    )
    transition.flags.writeable = False
    process_covariance.flags.writeable = False
    return transition, process_covariance


def _require_identifier(value: object, *, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty trimmed string")
    if not value.isascii():
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{label} must be valid UTF-8") from exc
    return value


def _require_u64(value: object, *, label: str) -> int:
    if type(value) is not int or not 0 <= value <= _U64_MAX:
        raise ValueError(f"{label} must be an unsigned 64-bit integer")
    return value


def _require_finite_number(value: object, *, label: str) -> float:
    if type(value) is float:
        if math.isfinite(value):
            return value
        raise ValueError(f"{label} must be a finite number")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{label} must be a finite number")
    return normalized


def _require_non_negative_number(value: object, *, label: str) -> float:
    if type(value) is float:
        if math.isfinite(value):
            if value < 0.0:
                raise ValueError(f"{label} must be non-negative")
            return value
        raise ValueError(f"{label} must be a finite number")
    normalized = _require_finite_number(value, label=label)
    if normalized < 0.0:
        raise ValueError(f"{label} must be non-negative")
    return normalized


def _require_vector(
    value: object,
    *,
    size: int,
    label: str,
) -> tuple[float, ...]:
    if type(value) is not tuple or len(value) != size:
        raise ValueError(f"{label} must be an immutable {size}-element tuple")
    if size == 2:
        v0, v1 = value
        if type(v0) is float and type(v1) is float and math.isfinite(v0) and math.isfinite(v1):
            return value
        return (
            _require_finite_number(v0, label=f"{label}[0]"),
            _require_finite_number(v1, label=f"{label}[1]"),
        )
    return tuple(_require_finite_number(component, label=f"{label}[{index}]") for index, component in enumerate(value))


def _require_covariance(value: object, *, label: str) -> tuple[tuple[float, ...], ...]:
    if type(value) is not tuple or len(value) != 4:
        raise ValueError(f"{label} must be an immutable 4x4 tuple")
    r0, r1, r2, r3 = value
    if (
        type(r0) is tuple
        and type(r1) is tuple
        and type(r2) is tuple
        and type(r3) is tuple
        and len(r0) == 4
        and len(r1) == 4
        and len(r2) == 4
        and len(r3) == 4
        and type(r0[0]) is float
        and type(r0[1]) is float
        and type(r0[2]) is float
        and type(r0[3]) is float
        and type(r1[0]) is float
        and type(r1[1]) is float
        and type(r1[2]) is float
        and type(r1[3]) is float
        and type(r2[0]) is float
        and type(r2[1]) is float
        and type(r2[2]) is float
        and type(r2[3]) is float
        and type(r3[0]) is float
        and type(r3[1]) is float
        and type(r3[2]) is float
        and type(r3[3]) is float
    ):
        a00, a01, a02, a03 = r0
        a10, a11, a12, a13 = r1
        a20, a21, a22, a23 = r2
        a30, a31, a32, a33 = r3
        if not (
            math.isfinite(a00)
            and math.isfinite(a01)
            and math.isfinite(a02)
            and math.isfinite(a03)
            and math.isfinite(a10)
            and math.isfinite(a11)
            and math.isfinite(a12)
            and math.isfinite(a13)
            and math.isfinite(a20)
            and math.isfinite(a21)
            and math.isfinite(a22)
            and math.isfinite(a23)
            and math.isfinite(a30)
            and math.isfinite(a31)
            and math.isfinite(a32)
            and math.isfinite(a33)
        ):
            # Delegate to _require_vector to produce the exact indexed label error.
            for index, row in enumerate(value):
                _require_vector(row, size=4, label=f"{label}[{index}]")
            raise ValueError(f"{label} must contain only finite numbers")
    else:
        rows = tuple(_require_vector(row, size=4, label=f"{label}[{index}]") for index, row in enumerate(value))
        a00, a01, a02, a03 = rows[0]
        a10, a11, a12, a13 = rows[1]
        a20, a21, a22, a23 = rows[2]
        a30, a31, a32, a33 = rows[3]

    if a00 < 0.0 or a11 < 0.0 or a22 < 0.0 or a33 < 0.0:
        raise ValueError(f"{label} has a negative diagonal")

    # Exact parity with np.allclose(cov, cov.T, rtol=_SYMMETRY_RTOL, atol=_SYMMETRY_ATOL):
    # every off-diagonal pair must satisfy |x - y| <= atol + rtol * |y| in both directions.
    for x, y in (
        (a01, a10),
        (a02, a20),
        (a03, a30),
        (a12, a21),
        (a13, a31),
        (a23, a32),
    ):
        if x != y:
            diff = abs(x - y)
            if diff > _SYMMETRY_ATOL + _SYMMETRY_RTOL * abs(y) or diff > _SYMMETRY_ATOL + _SYMMETRY_RTOL * abs(x):
                raise ValueError(f"{label} must be symmetric")

    s00 = (a00 + a00) * 0.5
    s11 = (a11 + a11) * 0.5
    s22 = (a22 + a22) * 0.5
    s33 = (a33 + a33) * 0.5
    s01 = (a01 + a10) * 0.5
    s02 = (a02 + a20) * 0.5
    s03 = (a03 + a30) * 0.5
    s12 = (a12 + a21) * 0.5
    s13 = (a13 + a31) * 0.5
    s23 = (a23 + a32) * 0.5

    # Fast analytical positive-definite verification (zero NumPy overhead):
    # By Higham Theorem 10.3 + Weyl's inequality, a 4x4 symmetric matrix with
    # strictly positive finite float64 Cholesky pivots has min eigenvalue
    # >= -2.3e-15 * max(|A|) >> -1e-10 * max(1, max(|A|)). Any zero, negative,
    # or non-finite pivot falls back to exact np.linalg.eigvalsh below.
    if s02 == 0.0 and s03 == 0.0 and s12 == 0.0 and s13 == 0.0:
        if s00 > 0.0 and s22 > 0.0:
            p1 = s11 - (s01 * s01) / s00
            p3 = s33 - (s23 * s23) / s22
            if p1 > 0.0 and p3 > 0.0 and math.isfinite(p1) and math.isfinite(p3):
                return (
                    (s00, s01, 0.0, 0.0),
                    (s01, s11, 0.0, 0.0),
                    (0.0, 0.0, s22, s23),
                    (0.0, 0.0, s23, s33),
                )
    elif s00 > 0.0:
        l00 = math.sqrt(s00)
        l10 = s01 / l00
        l20 = s02 / l00
        l30 = s03 / l00
        p1 = s11 - l10 * l10
        if p1 > 0.0:
            l11 = math.sqrt(p1)
            l21 = (s12 - l20 * l10) / l11
            l31 = (s13 - l30 * l10) / l11
            p2 = s22 - l20 * l20 - l21 * l21
            if p2 > 0.0:
                l22 = math.sqrt(p2)
                l32 = (s23 - l30 * l20 - l31 * l21) / l22
                p3 = s33 - l30 * l30 - l31 * l31 - l32 * l32
                if p3 > 0.0 and math.isfinite(p3):
                    return (
                        (s00, s01, s02, s03),
                        (s01, s11, s12, s13),
                        (s02, s12, s22, s23),
                        (s03, s13, s23, s33),
                    )

    covariance = np.array(
        (
            (s00, s01, s02, s03),
            (s01, s11, s12, s13),
            (s02, s12, s22, s23),
            (s03, s13, s23, s33),
        ),
        dtype=np.float64,
    )
    eigenvalues = np.linalg.eigvalsh(covariance)
    eigen_tolerance = -_PSD_RELATIVE_TOLERANCE * max(
        1.0,
        float(np.max(np.abs(covariance))),
    )
    if float(np.min(eigenvalues)) < eigen_tolerance:
        raise ValueError(f"{label} must be positive semidefinite")
    return tuple(tuple(row) for row in covariance.tolist())


def _detach_float_pair(value: Any, memo: dict[int, Any]) -> Any:
    if type(value) is tuple and len(value) == 2 and type(value[0]) is float and type(value[1]) is float:
        return value
    return copy.deepcopy(value, memo)


def _detach_covariance(value: Any, memo: dict[int, Any]) -> Any:
    if type(value) is tuple and len(value) == 4:
        r0, r1, r2, r3 = value
        if (
            type(r0) is tuple
            and type(r1) is tuple
            and type(r2) is tuple
            and type(r3) is tuple
            and len(r0) == 4
            and len(r1) == 4
            and len(r2) == 4
            and len(r3) == 4
            and type(r0[0]) is float
            and type(r0[1]) is float
            and type(r0[2]) is float
            and type(r0[3]) is float
            and type(r1[0]) is float
            and type(r1[1]) is float
            and type(r1[2]) is float
            and type(r1[3]) is float
            and type(r2[0]) is float
            and type(r2[1]) is float
            and type(r2[2]) is float
            and type(r2[3]) is float
            and type(r3[0]) is float
            and type(r3[1]) is float
            and type(r3[2]) is float
            and type(r3[3]) is float
        ):
            return value
    return copy.deepcopy(value, memo)


def _modeled_role(identity: ObserverTrackSupportIdentity) -> SensorModeledRole:
    try:
        return SensorModeledRole(identity.attachment_identity.modeled_role)
    except ValueError as exc:
        raise ValueError(
            "observer track support modeled role is not a SensorModeledRole",
        ) from exc


def observer_track_support_role_is_supported(
    *,
    sensor_type: SensorType,
    modeled_role: SensorModeledRole,
) -> bool:
    """Return the closed Phase 118 radar-support policy decision."""
    if not isinstance(sensor_type, SensorType):
        raise ValueError("observer track support sensor_type must be a SensorType")
    if not isinstance(modeled_role, SensorModeledRole):
        raise ValueError(
            "observer track support modeled_role must be a SensorModeledRole",
        )
    return sensor_type is SensorType.RADAR and modeled_role in OBSERVER_TRACK_SUPPORT_RADAR_ROLES


@dataclass(frozen=True, slots=True, kw_only=True)
class ObserverTrackSupportIdentity:
    """Stable identity of one observer attachment supporting one target."""

    attachment_identity: TacticalAttachmentIdentity
    target_id: str

    def __post_init__(self) -> None:
        if type(self.attachment_identity) is not TacticalAttachmentIdentity:
            raise ValueError(
                "observer track support attachment_identity must be a TacticalAttachmentIdentity",
            )
        object.__setattr__(
            self,
            "target_id",
            _require_identifier(
                self.target_id,
                label="observer track support target_id",
            ),
        )

    @property
    def key(self) -> tuple[str, str, int, str, str, str]:
        """Return the complete non-overwriting support-map key."""
        attachment = self.attachment_identity
        return (
            attachment.reporting_side,
            attachment.observer_unit_id,
            attachment.source_equipment_index,
            attachment.sensor_id,
            attachment.modeled_role,
            self.target_id,
        )

    def sort_key(self) -> tuple[bytes, bytes, int, bytes, bytes, bytes]:
        """Return canonical UTF-8 identity order for checkpoint state."""
        return (
            *self.attachment_identity.sort_key(),
            self.target_id.encode("utf-8"),
        )

    def _order_key(self) -> tuple[str, str, int, str, str, str]:
        """Return canonical UTF-8-equivalent order without byte encoding."""
        attachment = self.attachment_identity
        return (
            attachment.reporting_side,
            attachment.observer_unit_id,
            attachment.source_equipment_index,
            attachment.sensor_id,
            attachment.modeled_role,
            self.target_id,
        )

    def get_state(self) -> dict[str, Any]:
        """Return strict JSON-compatible identity state."""
        return _identity_to_state(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> ObserverTrackSupportIdentity:
        """Detach this frozen scalar identity without generic reconstruction."""
        prior = memo.get(id(self))
        if prior is not None:
            return prior
        detached = object.__new__(type(self))
        memo[id(self)] = detached
        attachment_identity = self.attachment_identity
        object.__setattr__(
            detached,
            "attachment_identity",
            (
                attachment_identity.__deepcopy__(memo)
                if type(attachment_identity) is TacticalAttachmentIdentity
                else copy.deepcopy(attachment_identity, memo)
            ),
        )
        target_id = self.target_id
        object.__setattr__(
            detached,
            "target_id",
            target_id if type(target_id) is str else copy.deepcopy(target_id, memo),
        )
        return detached


@dataclass(frozen=True, slots=True, kw_only=True)
class _ObserverTrackSupportRecord:
    """Shared immutable estimator and chronology fields."""

    identity: ObserverTrackSupportIdentity
    fusion_track_id: str
    sensor_type: SensorType
    observation_ordinal: int
    observation_time_s: float
    native_period: int
    native_phase_residue: int
    native_due_ordinal: int
    position_m: tuple[float, float]
    velocity_mps: tuple[float, float]
    covariance: tuple[
        tuple[float, float, float, float],
        tuple[float, float, float, float],
        tuple[float, float, float, float],
        tuple[float, float, float, float],
    ]

    def __post_init__(self) -> None:
        if type(self.identity) is not ObserverTrackSupportIdentity:
            raise ValueError(
                "observer track support identity must be an ObserverTrackSupportIdentity",
            )
        object.__setattr__(
            self,
            "fusion_track_id",
            _require_identifier(
                self.fusion_track_id,
                label="observer track support fusion_track_id",
            ),
        )
        if not isinstance(self.sensor_type, SensorType):
            raise ValueError(
                "observer track support sensor_type must be a SensorType",
            )
        if not (
            self.sensor_type is SensorType.RADAR
            and self.identity.attachment_identity.modeled_role in _SUPPORTED_RADAR_ROLE_VALUES
        ):
            modeled_role = _modeled_role(self.identity)
            if not observer_track_support_role_is_supported(
                sensor_type=self.sensor_type,
                modeled_role=modeled_role,
            ):
                raise ValueError(
                    "observer track support requires one of the seven supported radar roles",
                )

        observation_ordinal = _require_u64(
            self.observation_ordinal,
            label="observer track support observation_ordinal",
        )
        object.__setattr__(self, "observation_ordinal", observation_ordinal)
        object.__setattr__(
            self,
            "observation_time_s",
            _require_non_negative_number(
                self.observation_time_s,
                label="observer track support observation_time_s",
            ),
        )
        native_period = _require_u64(
            self.native_period,
            label="observer track support native_period",
        )
        if native_period == 0:
            raise ValueError("observer track support native_period must be positive")
        object.__setattr__(self, "native_period", native_period)
        native_phase_residue = _require_u64(
            self.native_phase_residue,
            label="observer track support native_phase_residue",
        )
        if native_phase_residue >= native_period:
            raise ValueError(
                "observer track support native_phase_residue must be below native_period",
            )
        object.__setattr__(
            self,
            "native_phase_residue",
            native_phase_residue,
        )
        native_due_ordinal = _require_u64(
            self.native_due_ordinal,
            label="observer track support native_due_ordinal",
        )
        phase_delta = (native_phase_residue - (observation_ordinal % native_period)) % native_period
        if phase_delta == 0:
            phase_delta = native_period
        expected_due = observation_ordinal + phase_delta
        if expected_due > _U64_MAX or native_due_ordinal != expected_due:
            raise ValueError(
                "observer track support native_due_ordinal must be the exact next native deadline",
            )
        object.__setattr__(self, "native_due_ordinal", native_due_ordinal)
        position = _require_vector(
            self.position_m,
            size=2,
            label="observer track support position_m",
        )
        velocity = _require_vector(
            self.velocity_mps,
            size=2,
            label="observer track support velocity_mps",
        )
        covariance = _require_covariance(
            self.covariance,
            label="observer track support covariance",
        )
        object.__setattr__(self, "position_m", position)
        object.__setattr__(self, "velocity_mps", velocity)
        object.__setattr__(self, "covariance", covariance)

    @property
    def position_uncertainty_m(self) -> float:
        """Return RMS horizontal position uncertainty from covariance."""
        return math.sqrt(self.covariance[0][0] + self.covariance[1][1])

    def estimated_range_m(
        self,
        *,
        observer_easting_m: float,
        observer_northing_m: float,
    ) -> float:
        """Return range to the local estimate, never current target truth."""
        observer_easting = _require_finite_number(
            observer_easting_m,
            label="observer easting",
        )
        observer_northing = _require_finite_number(
            observer_northing_m,
            label="observer northing",
        )
        return math.hypot(
            self.position_m[0] - observer_easting,
            self.position_m[1] - observer_northing,
        )

    def is_within_limits(
        self,
        *,
        observer_easting_m: float,
        observer_northing_m: float,
        reach_m: float,
        max_position_uncertainty_m: float,
    ) -> bool:
        """Return whether uncertainty is bounded and reach is conservative."""
        reach = _require_non_negative_number(reach_m, label="observer support reach_m")
        max_uncertainty = _require_non_negative_number(
            max_position_uncertainty_m,
            label="observer support max_position_uncertainty_m",
        )
        uncertainty = self.position_uncertainty_m
        estimated_range = self.estimated_range_m(
            observer_easting_m=observer_easting_m,
            observer_northing_m=observer_northing_m,
        )
        return uncertainty < max_uncertainty and estimated_range + uncertainty <= reach

    def _copy_record_fields(self, detached: _ObserverTrackSupportRecord, memo: dict[int, Any]) -> None:
        identity = self.identity
        object.__setattr__(
            detached,
            "identity",
            (
                identity.__deepcopy__(memo)
                if type(identity) is ObserverTrackSupportIdentity
                else copy.deepcopy(identity, memo)
            ),
        )
        fusion_track_id = self.fusion_track_id
        object.__setattr__(
            detached,
            "fusion_track_id",
            fusion_track_id if type(fusion_track_id) is str else copy.deepcopy(fusion_track_id, memo),
        )
        sensor_type = self.sensor_type
        object.__setattr__(
            detached,
            "sensor_type",
            sensor_type if type(sensor_type) is SensorType else copy.deepcopy(sensor_type, memo),
        )
        observation_ordinal = self.observation_ordinal
        object.__setattr__(
            detached,
            "observation_ordinal",
            observation_ordinal if type(observation_ordinal) is int else copy.deepcopy(observation_ordinal, memo),
        )
        observation_time_s = self.observation_time_s
        object.__setattr__(
            detached,
            "observation_time_s",
            observation_time_s if type(observation_time_s) is float else copy.deepcopy(observation_time_s, memo),
        )
        native_period = self.native_period
        object.__setattr__(
            detached,
            "native_period",
            native_period if type(native_period) is int else copy.deepcopy(native_period, memo),
        )
        native_phase_residue = self.native_phase_residue
        object.__setattr__(
            detached,
            "native_phase_residue",
            native_phase_residue if type(native_phase_residue) is int else copy.deepcopy(native_phase_residue, memo),
        )
        native_due_ordinal = self.native_due_ordinal
        object.__setattr__(
            detached,
            "native_due_ordinal",
            native_due_ordinal if type(native_due_ordinal) is int else copy.deepcopy(native_due_ordinal, memo),
        )
        object.__setattr__(detached, "position_m", _detach_float_pair(self.position_m, memo))
        object.__setattr__(detached, "velocity_mps", _detach_float_pair(self.velocity_mps, memo))
        object.__setattr__(detached, "covariance", _detach_covariance(self.covariance, memo))


@dataclass(frozen=True, slots=True, kw_only=True)
class ObserverTrackSupportState(_ObserverTrackSupportRecord):
    """A successful attachment measurement retained until native readiness."""

    def project(
        self,
        *,
        projection_ordinal: int,
        projection_time_s: float,
        process_noise_std_mps2: float,
    ) -> ObserverTrackSupportEvidence:
        """Project a deferred support record deterministically without RNG."""
        ordinal = _require_u64(
            projection_ordinal,
            label="observer track support projection_ordinal",
        )
        if not self.observation_ordinal < ordinal < self.native_due_ordinal:
            raise ValueError(
                "observer track support projection ordinal must be after observation and before native due",
            )
        projection_time = _require_non_negative_number(
            projection_time_s,
            label="observer track support projection_time_s",
        )
        if projection_time < self.observation_time_s:
            raise ValueError("observer track support projection time cannot move backwards")
        process_noise = _require_non_negative_number(
            process_noise_std_mps2,
            label="observer track support process_noise_std_mps2",
        )

        elapsed_s = projection_time - self.observation_time_s
        transition, process_covariance = _cached_cv_projection_matrices(
            elapsed_s,
            process_noise,
        )
        state = np.array((*self.position_m, *self.velocity_mps), dtype=np.float64)
        covariance = np.array(self.covariance, dtype=np.float64)
        projected_state = transition @ state
        projected_covariance = transition @ covariance @ transition.T + process_covariance
        projected_covariance = (projected_covariance + projected_covariance.T) * 0.5
        if not np.all(np.isfinite(projected_state)) or not np.all(
            np.isfinite(projected_covariance),
        ):
            raise ValueError("observer track support projection must remain finite")

        ps = projected_state.tolist()
        pc = projected_covariance.tolist()
        return ObserverTrackSupportEvidence(
            identity=self.identity,
            fusion_track_id=self.fusion_track_id,
            sensor_type=self.sensor_type,
            observation_ordinal=self.observation_ordinal,
            observation_time_s=self.observation_time_s,
            native_period=self.native_period,
            native_phase_residue=self.native_phase_residue,
            native_due_ordinal=self.native_due_ordinal,
            projection_ordinal=ordinal,
            projection_time_s=projection_time,
            position_m=(ps[0], ps[1]),
            velocity_mps=(ps[2], ps[3]),
            covariance=(
                tuple(pc[0]),
                tuple(pc[1]),
                tuple(pc[2]),
                tuple(pc[3]),
            ),
        )

    def get_state(self) -> dict[str, Any]:
        """Return strict JSON-compatible support state."""
        return observer_track_support_state_to_state(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> ObserverTrackSupportState:
        """Detach this frozen scalar support state without generic reconstruction."""
        prior = memo.get(id(self))
        if prior is not None:
            return prior
        detached = object.__new__(type(self))
        memo[id(self)] = detached
        self._copy_record_fields(detached, memo)
        return detached


@dataclass(frozen=True, slots=True, kw_only=True)
class ObserverTrackSupportEvidence(_ObserverTrackSupportRecord):
    """Decision-bound deterministic projection of one support record."""

    projection_ordinal: int
    projection_time_s: float

    def __post_init__(self) -> None:
        _ObserverTrackSupportRecord.__post_init__(self)
        projection_ordinal = _require_u64(
            self.projection_ordinal,
            label="observer track support projection_ordinal",
        )
        if not self.observation_ordinal < projection_ordinal < self.native_due_ordinal:
            raise ValueError(
                "observer track support projection ordinal must be after observation and before native due",
            )
        object.__setattr__(self, "projection_ordinal", projection_ordinal)
        projection_time = _require_non_negative_number(
            self.projection_time_s,
            label="observer track support projection_time_s",
        )
        if projection_time < self.observation_time_s:
            raise ValueError("observer track support projection time cannot move backwards")
        object.__setattr__(self, "projection_time_s", projection_time)

    def get_state(self) -> dict[str, Any]:
        """Return strict JSON-compatible decision evidence state."""
        return observer_track_support_evidence_to_state(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> ObserverTrackSupportEvidence:
        """Detach this frozen scalar decision evidence without generic reconstruction."""
        prior = memo.get(id(self))
        if prior is not None:
            return prior
        detached = object.__new__(type(self))
        memo[id(self)] = detached
        self._copy_record_fields(detached, memo)
        projection_ordinal = self.projection_ordinal
        object.__setattr__(
            detached,
            "projection_ordinal",
            projection_ordinal if type(projection_ordinal) is int else copy.deepcopy(projection_ordinal, memo),
        )
        projection_time_s = self.projection_time_s
        object.__setattr__(
            detached,
            "projection_time_s",
            projection_time_s if type(projection_time_s) is float else copy.deepcopy(projection_time_s, memo),
        )
        return detached


_IDENTITY_KEYS = frozenset(
    {
        "reporting_side",
        "observer_unit_id",
        "source_equipment_index",
        "sensor_id",
        "modeled_role",
        "target_id",
    }
)
_RECORD_KEYS = frozenset(
    {
        "identity",
        "fusion_track_id",
        "sensor_type",
        "observation_ordinal",
        "observation_time_s",
        "native_period",
        "native_phase_residue",
        "native_due_ordinal",
        "position_m",
        "velocity_mps",
        "covariance",
    }
)
_EVIDENCE_KEYS = _RECORD_KEYS | {"projection_ordinal", "projection_time_s"}


def _identity_to_state(identity: ObserverTrackSupportIdentity) -> dict[str, Any]:
    attachment = identity.attachment_identity
    return {
        "reporting_side": attachment.reporting_side,
        "observer_unit_id": attachment.observer_unit_id,
        "source_equipment_index": attachment.source_equipment_index,
        "sensor_id": attachment.sensor_id,
        "modeled_role": attachment.modeled_role,
        "target_id": identity.target_id,
    }


def _identity_from_state(value: object, *, label: str) -> ObserverTrackSupportIdentity:
    if not isinstance(value, dict) or set(value) != _IDENTITY_KEYS:
        raise ValueError(f"{label} has invalid key topology")
    return ObserverTrackSupportIdentity(
        attachment_identity=TacticalAttachmentIdentity(
            reporting_side=value["reporting_side"],
            observer_unit_id=value["observer_unit_id"],
            source_equipment_index=value["source_equipment_index"],
            sensor_id=value["sensor_id"],
            modeled_role=value["modeled_role"],
        ),
        target_id=value["target_id"],
    )


def _sensor_type_from_state(value: object, *, label: str) -> SensorType:
    if type(value) is not str:
        raise ValueError(f"{label} must name a SensorType")
    try:
        return SensorType[value]
    except KeyError as exc:
        raise ValueError(f"{label} must name a SensorType") from exc


def _tuple_from_state(value: object, *, size: int, label: str) -> tuple[object, ...]:
    if not isinstance(value, list) or len(value) != size:
        raise ValueError(f"{label} must be a {size}-element list")
    return tuple(value)


def _covariance_from_state(value: object, *, label: str) -> tuple[tuple[object, ...], ...]:
    rows = _tuple_from_state(value, size=4, label=label)
    return tuple(_tuple_from_state(row, size=4, label=f"{label}[{index}]") for index, row in enumerate(rows))


def _record_to_state(record: _ObserverTrackSupportRecord) -> dict[str, Any]:
    identity = record.identity
    attachment = identity.attachment_identity
    sensor_type = record.sensor_type
    cov = record.covariance
    return {
        "identity": {
            "reporting_side": attachment.reporting_side,
            "observer_unit_id": attachment.observer_unit_id,
            "source_equipment_index": attachment.source_equipment_index,
            "sensor_id": attachment.sensor_id,
            "modeled_role": attachment.modeled_role,
            "target_id": identity.target_id,
        },
        "fusion_track_id": record.fusion_track_id,
        "sensor_type": _SENSOR_TYPE_NAMES[sensor_type] if type(sensor_type) is SensorType else sensor_type.name,
        "observation_ordinal": record.observation_ordinal,
        "observation_time_s": record.observation_time_s,
        "native_period": record.native_period,
        "native_phase_residue": record.native_phase_residue,
        "native_due_ordinal": record.native_due_ordinal,
        "position_m": list(record.position_m),
        "velocity_mps": list(record.velocity_mps),
        "covariance": [list(cov[0]), list(cov[1]), list(cov[2]), list(cov[3])],
    }


def _observer_track_supports_fingerprint(
    supports: tuple[ObserverTrackSupportState, ...],
) -> str:
    """Compute a live tamper-sensitive SHA-256 over canonical support records."""
    if not supports:
        return hashlib.sha256(b"").hexdigest()
    hasher = hashlib.sha256()
    update = hasher.update
    pack_floats = _PACK_21_DOUBLES
    isfinite = math.isfinite
    for support in supports:
        if type(support) is not ObserverTrackSupportState:
            raise ValueError("support must be an ObserverTrackSupportState")
        ident = support.identity
        att = ident.attachment_identity if type(ident) is ObserverTrackSupportIdentity else None
        st = support.sensor_type
        pos = support.position_m
        vel = support.velocity_mps
        cov = support.covariance
        if (
            att is not None
            and type(att) is TacticalAttachmentIdentity
            and type(att.reporting_side) is str
            and type(att.observer_unit_id) is str
            and type(att.source_equipment_index) is int
            and type(att.sensor_id) is str
            and type(att.modeled_role) is str
            and type(ident.target_id) is str
            and type(support.fusion_track_id) is str
            and type(st) is SensorType
            and type(support.observation_ordinal) is int
            and type(support.observation_time_s) is float
            and isfinite(support.observation_time_s)
            and type(support.native_period) is int
            and type(support.native_phase_residue) is int
            and type(support.native_due_ordinal) is int
            and type(pos) is tuple
            and len(pos) == 2
            and type(pos[0]) is float
            and type(pos[1]) is float
            and isfinite(pos[0])
            and isfinite(pos[1])
            and type(vel) is tuple
            and len(vel) == 2
            and type(vel[0]) is float
            and type(vel[1]) is float
            and isfinite(vel[0])
            and isfinite(vel[1])
            and type(cov) is tuple
            and len(cov) == 4
        ):
            r0, r1, r2, r3 = cov
            if (
                type(r0) is tuple
                and type(r1) is tuple
                and type(r2) is tuple
                and type(r3) is tuple
                and len(r0) == 4
                and len(r1) == 4
                and len(r2) == 4
                and len(r3) == 4
                and type(r0[0]) is float
                and type(r0[1]) is float
                and type(r0[2]) is float
                and type(r0[3]) is float
                and type(r1[0]) is float
                and type(r1[1]) is float
                and type(r1[2]) is float
                and type(r1[3]) is float
                and type(r2[0]) is float
                and type(r2[1]) is float
                and type(r2[2]) is float
                and type(r2[3]) is float
                and type(r3[0]) is float
                and type(r3[1]) is float
                and type(r3[2]) is float
                and type(r3[3]) is float
                and isfinite(r0[0])
                and isfinite(r0[1])
                and isfinite(r0[2])
                and isfinite(r0[3])
                and isfinite(r1[0])
                and isfinite(r1[1])
                and isfinite(r1[2])
                and isfinite(r1[3])
                and isfinite(r2[0])
                and isfinite(r2[1])
                and isfinite(r2[2])
                and isfinite(r2[3])
                and isfinite(r3[0])
                and isfinite(r3[1])
                and isfinite(r3[2])
                and isfinite(r3[3])
            ):
                update(
                    f"S|{att.reporting_side!r}|{att.observer_unit_id!r}|{att.source_equipment_index}|"
                    f"{att.sensor_id!r}|{att.modeled_role!r}|{ident.target_id!r}|"
                    f"{support.fusion_track_id!r}|{_SENSOR_TYPE_NAMES[st]}|"
                    f"{support.observation_ordinal}|{support.native_period}|"
                    f"{support.native_phase_residue}|{support.native_due_ordinal}|".encode("utf-8")
                )
                update(
                    pack_floats(
                        support.observation_time_s,
                        pos[0],
                        pos[1],
                        vel[0],
                        vel[1],
                        r0[0],
                        r0[1],
                        r0[2],
                        r0[3],
                        r1[0],
                        r1[1],
                        r1[2],
                        r1[3],
                        r2[0],
                        r2[1],
                        r2[2],
                        r2[3],
                        r3[0],
                        r3[1],
                        r3[2],
                        r3[3],
                    )
                )
                continue
        update(b"F:")
        update(
            json.dumps(
                _record_to_state(support),
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        update(b";")
    return hasher.hexdigest()


def _record_kwargs_from_state(value: dict[str, Any], *, label: str) -> dict[str, Any]:
    return {
        "identity": _identity_from_state(value["identity"], label=f"{label}.identity"),
        "fusion_track_id": value["fusion_track_id"],
        "sensor_type": _sensor_type_from_state(
            value["sensor_type"],
            label=f"{label}.sensor_type",
        ),
        "observation_ordinal": value["observation_ordinal"],
        "observation_time_s": value["observation_time_s"],
        "native_period": value["native_period"],
        "native_phase_residue": value["native_phase_residue"],
        "native_due_ordinal": value["native_due_ordinal"],
        "position_m": _tuple_from_state(
            value["position_m"],
            size=2,
            label=f"{label}.position_m",
        ),
        "velocity_mps": _tuple_from_state(
            value["velocity_mps"],
            size=2,
            label=f"{label}.velocity_mps",
        ),
        "covariance": _covariance_from_state(
            value["covariance"],
            label=f"{label}.covariance",
        ),
    }


def observer_track_support_state_to_state(
    support: ObserverTrackSupportState,
) -> dict[str, Any]:
    """Return strict JSON-compatible state for one retained support."""
    if type(support) is not ObserverTrackSupportState:
        raise ValueError("support must be an ObserverTrackSupportState")
    return _record_to_state(support)


def observer_track_support_state_from_state(
    state: object,
) -> ObserverTrackSupportState:
    """Validate and restore one retained support record."""
    if not isinstance(state, dict) or set(state) != _RECORD_KEYS:
        raise ValueError("observer track support state has invalid key topology")
    return ObserverTrackSupportState(
        **_record_kwargs_from_state(
            state,
            label="observer track support state",
        ),
    )


def observer_track_support_evidence_to_state(
    evidence: ObserverTrackSupportEvidence,
) -> dict[str, Any]:
    """Return strict JSON-compatible state for decision support evidence."""
    if type(evidence) is not ObserverTrackSupportEvidence:
        raise ValueError("evidence must be an ObserverTrackSupportEvidence")
    state = _record_to_state(evidence)
    state.update(
        {
            "projection_ordinal": evidence.projection_ordinal,
            "projection_time_s": evidence.projection_time_s,
        }
    )
    return state


def observer_track_support_evidence_from_state(
    state: object,
) -> ObserverTrackSupportEvidence:
    """Validate and restore one decision-bound support projection."""
    if not isinstance(state, dict) or set(state) != _EVIDENCE_KEYS:
        raise ValueError("observer track support evidence has invalid key topology")
    return ObserverTrackSupportEvidence(
        **_record_kwargs_from_state(
            state,
            label="observer track support evidence",
        ),
        projection_ordinal=state["projection_ordinal"],
        projection_time_s=state["projection_time_s"],
    )


__all__ = [
    "OBSERVER_TRACK_SUPPORT_RADAR_ROLES",
    "ObserverTrackSupportEvidence",
    "ObserverTrackSupportIdentity",
    "ObserverTrackSupportState",
    "observer_track_support_evidence_from_state",
    "observer_track_support_evidence_to_state",
    "observer_track_support_role_is_supported",
    "observer_track_support_state_from_state",
    "observer_track_support_state_to_state",
]
