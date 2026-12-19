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
_SENSOR_TYPE_NAME_BYTES: dict[SensorType, bytes] = {
    member: f"\x00{member.name}\x00".encode("ascii") for member in SensorType
}
_PACK_21_DOUBLES = struct.Struct("<21d").pack
_PACK_4Q_21D = struct.Struct("<4Q21d").pack
_NEW_OBJ = object.__new__
_ATT_SET_SIDE = TacticalAttachmentIdentity.reporting_side.__set__
_ATT_SET_OBS = TacticalAttachmentIdentity.observer_unit_id.__set__
_ATT_SET_IDX = TacticalAttachmentIdentity.source_equipment_index.__set__
_ATT_SET_SEN = TacticalAttachmentIdentity.sensor_id.__set__
_ATT_SET_ROLE = TacticalAttachmentIdentity.modeled_role.__set__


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
    if type(value) is str and value:
        if value.isascii() and value[0] > " " and value[-1] > " ":
            return value
        if value == value.strip():
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError(f"{label} must be valid UTF-8") from exc
            return value
    raise ValueError(f"{label} must be a non-empty trimmed string")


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
    t = type
    tup = tuple
    flt = float
    if t(value) is not tup or len(value) != 4:
        raise ValueError(f"{label} must be an immutable 4x4 tuple")
    r0, r1, r2, r3 = value
    exact_tuple = (
        t(r0) is tup
        and t(r1) is tup
        and t(r2) is tup
        and t(r3) is tup
        and len(r0) == 4
        and len(r1) == 4
        and len(r2) == 4
        and len(r3) == 4
    )
    if exact_tuple:
        a00, a01, a02, a03 = r0
        a10, a11, a12, a13 = r1
        a20, a21, a22, a23 = r2
        a30, a31, a32, a33 = r3
        if (
            t(a00) is flt
            and t(a01) is flt
            and t(a02) is flt
            and t(a03) is flt
            and t(a10) is flt
            and t(a11) is flt
            and t(a12) is flt
            and t(a13) is flt
            and t(a20) is flt
            and t(a21) is flt
            and t(a22) is flt
            and t(a23) is flt
            and t(a30) is flt
            and t(a31) is flt
            and t(a32) is flt
            and t(a33) is flt
        ):
            if (
                a00 * 0.0
                + a01 * 0.0
                + a02 * 0.0
                + a03 * 0.0
                + a10 * 0.0
                + a11 * 0.0
                + a12 * 0.0
                + a13 * 0.0
                + a20 * 0.0
                + a21 * 0.0
                + a22 * 0.0
                + a23 * 0.0
                + a30 * 0.0
                + a31 * 0.0
                + a32 * 0.0
                + a33 * 0.0
            ) != 0.0:
                for index, row in enumerate(value):
                    _require_vector(row, size=4, label=f"{label}[{index}]")
                raise ValueError(f"{label} must contain only finite numbers")
        else:
            exact_tuple = False
    if not exact_tuple:
        rows = tup(_require_vector(row, size=4, label=f"{label}[{index}]") for index, row in enumerate(value))
        a00, a01, a02, a03 = rows[0]
        a10, a11, a12, a13 = rows[1]
        a20, a21, a22, a23 = rows[2]
        a30, a31, a32, a33 = rows[3]

    if a00 < 0.0 or a11 < 0.0 or a22 < 0.0 or a33 < 0.0:
        raise ValueError(f"{label} has a negative diagonal")

    # Fast exact-symmetry check (avoids 7 tuple allocations in common symmetric case).
    if a01 == a10 and a02 == a20 and a03 == a30 and a12 == a21 and a13 == a31 and a23 == a32:
        if a00 < 1e300 and a11 < 1e300 and a22 < 1e300 and a33 < 1e300:
            s00, s11, s22, s33 = a00, a11, a22, a33
            s01, s02, s03, s12, s13, s23 = a01, a02, a03, a12, a13, a23
            can_reuse_input = exact_tuple
        else:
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
            can_reuse_input = False
    else:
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
        can_reuse_input = False

    # Fast analytical positive-definite verification (zero NumPy overhead):
    # By Higham Theorem 10.3 + Weyl's inequality, a 4x4 symmetric matrix with
    # strictly positive finite float64 Cholesky pivots has min eigenvalue
    # >= -2.3e-15 * max(|A|) >> -1e-10 * max(1, max(|A|)). Any zero, negative,
    # or non-finite pivot falls back to exact np.linalg.eigvalsh below.
    if s02 == 0.0 and s03 == 0.0 and s12 == 0.0 and s13 == 0.0:
        if s00 > 0.0 and s22 > 0.0:
            p1 = s11 - (s01 * s01) / s00
            p3 = s33 - (s23 * s23) / s22
            if p1 > 0.0 and p3 > 0.0 and (p1 * 0.0 + p3 * 0.0) == 0.0:
                if can_reuse_input:
                    return value  # type: ignore[return-value]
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
                if p3 > 0.0 and p3 * 0.0 == 0.0:
                    if can_reuse_input:
                        return value  # type: ignore[return-value]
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
    return tup(tup(row) for row in covariance.tolist())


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
        tid = self.target_id
        if not (type(tid) is str and tid and tid.isascii() and tid[0] > " " and tid[-1] > " "):
            _require_identifier(
                tid,
                label="observer track support target_id",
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
        ident = self.identity
        if type(ident) is not ObserverTrackSupportIdentity:
            raise ValueError(
                "observer track support identity must be an ObserverTrackSupportIdentity",
            )
        ftid = self.fusion_track_id
        if not (type(ftid) is str and ftid and ftid.isascii() and ftid[0] > " " and ftid[-1] > " "):
            _require_identifier(
                ftid,
                label="observer track support fusion_track_id",
            )
        st = self.sensor_type
        if st is not SensorType.RADAR or ident.attachment_identity.modeled_role not in _SUPPORTED_RADAR_ROLE_VALUES:
            if not isinstance(st, SensorType):
                raise ValueError(
                    "observer track support sensor_type must be a SensorType",
                )
            modeled_role = _modeled_role(ident)
            if not observer_track_support_role_is_supported(
                sensor_type=st,
                modeled_role=modeled_role,
            ):
                raise ValueError(
                    "observer track support requires one of the seven supported radar roles",
                )

        observation_ordinal = self.observation_ordinal
        if type(observation_ordinal) is not int or not 0 <= observation_ordinal <= _U64_MAX:
            _require_u64(observation_ordinal, label="observer track support observation_ordinal")
        obs_time = self.observation_time_s
        if not (type(obs_time) is float and obs_time >= 0.0 and obs_time * 0.0 == 0.0):
            object.__setattr__(
                self,
                "observation_time_s",
                _require_non_negative_number(
                    obs_time,
                    label="observer track support observation_time_s",
                ),
            )
        native_period = self.native_period
        if type(native_period) is not int or not 0 < native_period <= _U64_MAX:
            native_period = _require_u64(native_period, label="observer track support native_period")
            if native_period == 0:
                raise ValueError("observer track support native_period must be positive")
        native_phase_residue = self.native_phase_residue
        if type(native_phase_residue) is not int or not 0 <= native_phase_residue <= _U64_MAX:
            _require_u64(native_phase_residue, label="observer track support native_phase_residue")
        if native_phase_residue >= native_period:
            raise ValueError(
                "observer track support native_phase_residue must be below native_period",
            )
        native_due_ordinal = self.native_due_ordinal
        if type(native_due_ordinal) is not int or not 0 <= native_due_ordinal <= _U64_MAX:
            _require_u64(native_due_ordinal, label="observer track support native_due_ordinal")
        phase_delta = (native_phase_residue - (observation_ordinal % native_period)) % native_period
        if phase_delta == 0:
            phase_delta = native_period
        expected_due = observation_ordinal + phase_delta
        if expected_due > _U64_MAX or native_due_ordinal != expected_due:
            raise ValueError(
                "observer track support native_due_ordinal must be the exact next native deadline",
            )
        pos = self.position_m
        if not (
            type(pos) is tuple
            and len(pos) == 2
            and type(pos[0]) is float
            and type(pos[1]) is float
            and (pos[0] * 0.0 + pos[1] * 0.0) == 0.0
        ):
            position = _require_vector(pos, size=2, label="observer track support position_m")
            object.__setattr__(self, "position_m", position)
        vel = self.velocity_mps
        if not (
            type(vel) is tuple
            and len(vel) == 2
            and type(vel[0]) is float
            and type(vel[1]) is float
            and (vel[0] * 0.0 + vel[1] * 0.0) == 0.0
        ):
            velocity = _require_vector(vel, size=2, label="observer track support velocity_mps")
            object.__setattr__(self, "velocity_mps", velocity)
        raw_cov = self.covariance
        covariance = _require_covariance(
            raw_cov,
            label="observer track support covariance",
        )
        if covariance is not raw_cov:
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
        if type(projection_ordinal) is int and 0 <= projection_ordinal <= _U64_MAX:
            ordinal = projection_ordinal
        else:
            ordinal = _require_u64(
                projection_ordinal,
                label="observer track support projection_ordinal",
            )
        if not self.observation_ordinal < ordinal < self.native_due_ordinal:
            raise ValueError(
                "observer track support projection ordinal must be after observation and before native due",
            )
        if type(projection_time_s) is float and projection_time_s >= 0.0 and projection_time_s * 0.0 == 0.0:
            projection_time = projection_time_s
        else:
            projection_time = _require_non_negative_number(
                projection_time_s,
                label="observer track support projection_time_s",
            )
        if projection_time < self.observation_time_s:
            raise ValueError("observer track support projection time cannot move backwards")
        if (
            type(process_noise_std_mps2) is float
            and process_noise_std_mps2 >= 0.0
            and process_noise_std_mps2 * 0.0 == 0.0
        ):
            process_noise = process_noise_std_mps2
        else:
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

        ps0, ps1, ps2, ps3 = projected_state.tolist()
        pc = projected_covariance.tolist()
        pc0 = pc[0]
        pc1 = pc[1]
        pc2 = pc[2]
        pc3 = pc[3]
        if (
            ps0 * 0.0
            + ps1 * 0.0
            + ps2 * 0.0
            + ps3 * 0.0
            + pc0[0] * 0.0
            + pc0[1] * 0.0
            + pc0[2] * 0.0
            + pc0[3] * 0.0
            + pc1[0] * 0.0
            + pc1[1] * 0.0
            + pc1[2] * 0.0
            + pc1[3] * 0.0
            + pc2[0] * 0.0
            + pc2[1] * 0.0
            + pc2[2] * 0.0
            + pc2[3] * 0.0
            + pc3[0] * 0.0
            + pc3[1] * 0.0
            + pc3[2] * 0.0
            + pc3[3] * 0.0
        ) != 0.0:
            raise ValueError("observer track support projection must remain finite")

        src_ident = self.identity
        if type(src_ident) is ObserverTrackSupportIdentity:
            src_att = src_ident.attachment_identity
            if type(src_att) is TacticalAttachmentIdentity:
                a_side = src_att.reporting_side
                a_obs = src_att.observer_unit_id
                a_idx = src_att.source_equipment_index
                a_sen = src_att.sensor_id
                a_role = src_att.modeled_role
                i_tgt = src_ident.target_id
                if (
                    type(a_side) is str
                    and a_side
                    and a_side.isascii()
                    and a_side[0] > " "
                    and a_side[-1] > " "
                    and type(a_obs) is str
                    and a_obs
                    and a_obs.isascii()
                    and a_obs[0] > " "
                    and a_obs[-1] > " "
                    and type(a_idx) is int
                    and 0 <= a_idx <= _U64_MAX
                    and type(a_sen) is str
                    and a_sen
                    and a_sen.isascii()
                    and a_sen[0] > " "
                    and a_sen[-1] > " "
                    and type(a_role) is str
                    and a_role
                    and a_role.isascii()
                    and a_role[0] > " "
                    and a_role[-1] > " "
                    and type(i_tgt) is str
                    and i_tgt
                    and i_tgt.isascii()
                    and i_tgt[0] > " "
                    and i_tgt[-1] > " "
                ):
                    detached_att = _NEW_OBJ(TacticalAttachmentIdentity)
                    _ATT_SET_SIDE(detached_att, a_side)
                    _ATT_SET_OBS(detached_att, a_obs)
                    _ATT_SET_IDX(detached_att, a_idx)
                    _ATT_SET_SEN(detached_att, a_sen)
                    _ATT_SET_ROLE(detached_att, a_role)
                    detached_ident = _NEW_OBJ(ObserverTrackSupportIdentity)
                    _ID_SET_ATT(detached_ident, detached_att)
                    _ID_SET_TGT(detached_ident, i_tgt)
                    ident_canonical = True
                else:
                    detached_ident = ObserverTrackSupportIdentity(
                        attachment_identity=TacticalAttachmentIdentity(
                            reporting_side=copy.deepcopy(a_side),
                            observer_unit_id=copy.deepcopy(a_obs),
                            source_equipment_index=copy.deepcopy(a_idx),
                            sensor_id=copy.deepcopy(a_sen),
                            modeled_role=copy.deepcopy(a_role),
                        ),
                        target_id=copy.deepcopy(i_tgt),
                    )
                    ident_canonical = False
            else:
                detached_ident = ObserverTrackSupportIdentity(
                    attachment_identity=copy.deepcopy(src_att),
                    target_id=copy.deepcopy(src_ident.target_id),
                )
                ident_canonical = False
        else:
            detached_ident = copy.deepcopy(src_ident)
            ident_canonical = False

        c00, c01, c02, c03 = pc0[0], pc0[1], pc0[2], pc0[3]
        c10, c11, c12, c13 = pc1[0], pc1[1], pc1[2], pc1[3]
        c20, c21, c22, c23 = pc2[0], pc2[1], pc2[2], pc2[3]
        c30, c31, c32, c33 = pc3[0], pc3[1], pc3[2], pc3[3]
        cov_tuple = (
            (c00, c01, c02, c03),
            (c10, c11, c12, c13),
            (c20, c21, c22, c23),
            (c30, c31, c32, c33),
        )

        # Fast-path direct construction when projected covariance is strictly PD via Cholesky
        # and all inherited fields on self are canonical (already validated on construction).
        if (
            ident_canonical
            and type(self) is ObserverTrackSupportState
            and c00 > 0.0
            and c11 >= 0.0
            and c22 >= 0.0
            and c33 >= 0.0
            and c01 == c10
            and c02 == c20
            and c03 == c30
            and c12 == c21
            and c13 == c31
            and c23 == c32
        ):
            l00 = math.sqrt(c00)
            l10 = c01 / l00
            l20 = c02 / l00
            l30 = c03 / l00
            d1 = c11 - l10 * l10
            if d1 > 0.0:
                l11 = math.sqrt(d1)
                l21 = (c12 - l20 * l10) / l11
                l31 = (c13 - l30 * l10) / l11
                d2 = c22 - l20 * l20 - l21 * l21
                if d2 > 0.0:
                    l22 = math.sqrt(d2)
                    l32 = (c23 - l30 * l20 - l31 * l21) / l22
                    d3 = c33 - l30 * l30 - l31 * l31 - l32 * l32
                    if d3 > 0.0:
                        ftid = self.fusion_track_id
                        st = self.sensor_type
                        obs_ord = self.observation_ordinal
                        obs_t = self.observation_time_s
                        n_per = self.native_period
                        n_res = self.native_phase_residue
                        n_due = self.native_due_ordinal
                        if (
                            type(ftid) is str
                            and ftid
                            and ftid.isascii()
                            and ftid[0] > " "
                            and ftid[-1] > " "
                            and st is SensorType.RADAR
                            and detached_ident.attachment_identity.modeled_role in _SUPPORTED_RADAR_ROLE_VALUES
                            and type(obs_ord) is int
                            and 0 <= obs_ord <= _U64_MAX
                            and type(obs_t) is float
                            and obs_t >= 0.0
                            and obs_t * 0.0 == 0.0
                            and type(n_per) is int
                            and 0 < n_per <= _U64_MAX
                            and type(n_res) is int
                            and 0 <= n_res < n_per
                            and type(n_due) is int
                            and 0 <= n_due <= _U64_MAX
                            and obs_ord + ((n_res - (obs_ord % n_per)) % n_per or n_per) == n_due
                        ):
                            ev = _NEW_OBJ(ObserverTrackSupportEvidence)
                            _EV_SET_IDENT(ev, detached_ident)
                            _EV_SET_FTID(ev, ftid)
                            _EV_SET_ST(ev, st)
                            _EV_SET_OO(ev, obs_ord)
                            _EV_SET_OT(ev, obs_t)
                            _EV_SET_NP(ev, n_per)
                            _EV_SET_NR(ev, n_res)
                            _EV_SET_ND(ev, n_due)
                            _EV_SET_PO(ev, ordinal)
                            _EV_SET_PT(ev, projection_time)
                            _EV_SET_POS(ev, (ps0, ps1))
                            _EV_SET_VEL(ev, (ps2, ps3))
                            _EV_SET_COV(ev, cov_tuple)
                            return ev

        return ObserverTrackSupportEvidence(
            identity=detached_ident,
            fusion_track_id=self.fusion_track_id,
            sensor_type=self.sensor_type,
            observation_ordinal=self.observation_ordinal,
            observation_time_s=self.observation_time_s,
            native_period=self.native_period,
            native_phase_residue=self.native_phase_residue,
            native_due_ordinal=self.native_due_ordinal,
            projection_ordinal=ordinal,
            projection_time_s=projection_time,
            position_m=(ps0, ps1),
            velocity_mps=(ps2, ps3),
            covariance=cov_tuple,
        )

    def _projected_within_limits(
        self,
        *,
        projection_ordinal: int,
        projection_time_s: float,
        process_noise_std_mps2: float,
        observer_easting_m: float,
        observer_northing_m: float,
        reach_m: float,
        max_position_uncertainty_m: float,
    ) -> bool:
        """Compute ``self.project(...).is_within_limits(...)`` without allocating evidence."""
        if type(self) is ObserverTrackSupportState:
            src_ident = self.identity
            ftid = self.fusion_track_id
            obs_ord = self.observation_ordinal
            obs_t = self.observation_time_s
            n_per = self.native_period
            n_res = self.native_phase_residue
            n_due = self.native_due_ordinal
            if (
                type(src_ident) is ObserverTrackSupportIdentity
                and type(src_ident.attachment_identity) is TacticalAttachmentIdentity
                and self.sensor_type is SensorType.RADAR
                and type(ftid) is str
                and ftid
                and ftid.isascii()
                and ftid[0] > " "
                and ftid[-1] > " "
                and type(obs_ord) is int
                and 0 <= obs_ord <= _U64_MAX
                and type(obs_t) is float
                and obs_t >= 0.0
                and obs_t * 0.0 == 0.0
                and type(n_per) is int
                and 0 < n_per <= _U64_MAX
                and type(n_res) is int
                and 0 <= n_res < n_per
                and type(n_due) is int
                and 0 <= n_due <= _U64_MAX
                and obs_ord + ((n_res - (obs_ord % n_per)) % n_per or n_per) == n_due
                and type(projection_ordinal) is int
                and obs_ord < projection_ordinal < n_due
                and projection_ordinal <= _U64_MAX
                and type(projection_time_s) is float
                and projection_time_s >= obs_t
                and projection_time_s * 0.0 == 0.0
                and type(process_noise_std_mps2) is float
                and process_noise_std_mps2 >= 0.0
                and process_noise_std_mps2 * 0.0 == 0.0
                and type(observer_easting_m) is float
                and type(observer_northing_m) is float
                and type(reach_m) is float
                and reach_m >= 0.0
                and type(max_position_uncertainty_m) is float
                and max_position_uncertainty_m >= 0.0
                and (
                    observer_easting_m * 0.0
                    + observer_northing_m * 0.0
                    + reach_m * 0.0
                    + max_position_uncertainty_m * 0.0
                )
                == 0.0
            ):
                src_att = src_ident.attachment_identity
                a_side = src_att.reporting_side
                a_obs = src_att.observer_unit_id
                a_idx = src_att.source_equipment_index
                a_sen = src_att.sensor_id
                a_role = src_att.modeled_role
                i_tgt = src_ident.target_id
                if (
                    type(a_side) is str
                    and a_side
                    and a_side.isascii()
                    and a_side[0] > " "
                    and a_side[-1] > " "
                    and type(a_obs) is str
                    and a_obs
                    and a_obs.isascii()
                    and a_obs[0] > " "
                    and a_obs[-1] > " "
                    and type(a_idx) is int
                    and 0 <= a_idx <= _U64_MAX
                    and type(a_sen) is str
                    and a_sen
                    and a_sen.isascii()
                    and a_sen[0] > " "
                    and a_sen[-1] > " "
                    and type(a_role) is str
                    and a_role in _SUPPORTED_RADAR_ROLE_VALUES
                    and type(i_tgt) is str
                    and i_tgt
                    and i_tgt.isascii()
                    and i_tgt[0] > " "
                    and i_tgt[-1] > " "
                ):
                    elapsed_s = projection_time_s - obs_t
                    transition, process_covariance = _cached_cv_projection_matrices(
                        elapsed_s,
                        process_noise_std_mps2,
                    )
                    state = np.array((*self.position_m, *self.velocity_mps), dtype=np.float64)
                    covariance = np.array(self.covariance, dtype=np.float64)
                    projected_state = transition @ state
                    projected_covariance = transition @ covariance @ transition.T + process_covariance
                    projected_covariance = (projected_covariance + projected_covariance.T) * 0.5
                    ps0, ps1, ps2, ps3 = projected_state.tolist()
                    pc = projected_covariance.tolist()
                    pc0, pc1, pc2, pc3 = pc[0], pc[1], pc[2], pc[3]
                    if (
                        ps0 * 0.0
                        + ps1 * 0.0
                        + ps2 * 0.0
                        + ps3 * 0.0
                        + pc0[0] * 0.0
                        + pc0[1] * 0.0
                        + pc0[2] * 0.0
                        + pc0[3] * 0.0
                        + pc1[0] * 0.0
                        + pc1[1] * 0.0
                        + pc1[2] * 0.0
                        + pc1[3] * 0.0
                        + pc2[0] * 0.0
                        + pc2[1] * 0.0
                        + pc2[2] * 0.0
                        + pc2[3] * 0.0
                        + pc3[0] * 0.0
                        + pc3[1] * 0.0
                        + pc3[2] * 0.0
                        + pc3[3] * 0.0
                    ) == 0.0:
                        c00, c01, c02, c03 = pc0[0], pc0[1], pc0[2], pc0[3]
                        c11, c12, c13 = pc1[1], pc1[2], pc1[3]
                        c22, c23, c33 = pc2[2], pc2[3], pc3[3]
                        if c00 > 0.0 and c11 >= 0.0 and c22 >= 0.0 and c33 >= 0.0:
                            l00 = math.sqrt(c00)
                            l10 = c01 / l00
                            l20 = c02 / l00
                            l30 = c03 / l00
                            d1 = c11 - l10 * l10
                            if d1 > 0.0:
                                l11 = math.sqrt(d1)
                                l21 = (c12 - l20 * l10) / l11
                                l31 = (c13 - l30 * l10) / l11
                                d2 = c22 - l20 * l20 - l21 * l21
                                if d2 > 0.0:
                                    l22 = math.sqrt(d2)
                                    l32 = (c23 - l30 * l20 - l31 * l21) / l22
                                    if c33 - l30 * l30 - l31 * l31 - l32 * l32 > 0.0:
                                        uncertainty = math.sqrt(c00 + c11)
                                        if uncertainty >= max_position_uncertainty_m:
                                            return False
                                        estimated_range = math.hypot(
                                            ps0 - observer_easting_m,
                                            ps1 - observer_northing_m,
                                        )
                                        return estimated_range + uncertainty <= reach_m
        return self.project(
            projection_ordinal=projection_ordinal,
            projection_time_s=projection_time_s,
            process_noise_std_mps2=process_noise_std_mps2,
        ).is_within_limits(
            observer_easting_m=observer_easting_m,
            observer_northing_m=observer_northing_m,
            reach_m=reach_m,
            max_position_uncertainty_m=max_position_uncertainty_m,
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
        projection_ordinal = self.projection_ordinal
        if type(projection_ordinal) is not int or not 0 <= projection_ordinal <= _U64_MAX:
            _require_u64(projection_ordinal, label="observer track support projection_ordinal")
        if not self.observation_ordinal < projection_ordinal < self.native_due_ordinal:
            raise ValueError(
                "observer track support projection ordinal must be after observation and before native due",
            )
        projection_time = self.projection_time_s
        if not (type(projection_time) is float and projection_time >= 0.0 and projection_time * 0.0 == 0.0):
            projection_time = _require_non_negative_number(
                projection_time,
                label="observer track support projection_time_s",
            )
            object.__setattr__(self, "projection_time_s", projection_time)
        if projection_time < self.observation_time_s:
            raise ValueError("observer track support projection time cannot move backwards")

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


_ID_SET_ATT = ObserverTrackSupportIdentity.attachment_identity.__set__
_ID_SET_TGT = ObserverTrackSupportIdentity.target_id.__set__

_SUP_SET_IDENT = ObserverTrackSupportState.identity.__set__
_SUP_SET_FTID = ObserverTrackSupportState.fusion_track_id.__set__
_SUP_SET_ST = ObserverTrackSupportState.sensor_type.__set__
_SUP_SET_OO = ObserverTrackSupportState.observation_ordinal.__set__
_SUP_SET_OT = ObserverTrackSupportState.observation_time_s.__set__
_SUP_SET_NP = ObserverTrackSupportState.native_period.__set__
_SUP_SET_NR = ObserverTrackSupportState.native_phase_residue.__set__
_SUP_SET_ND = ObserverTrackSupportState.native_due_ordinal.__set__
_SUP_SET_POS = ObserverTrackSupportState.position_m.__set__
_SUP_SET_VEL = ObserverTrackSupportState.velocity_mps.__set__
_SUP_SET_COV = ObserverTrackSupportState.covariance.__set__

_EV_SET_IDENT = ObserverTrackSupportEvidence.identity.__set__
_EV_SET_FTID = ObserverTrackSupportEvidence.fusion_track_id.__set__
_EV_SET_ST = ObserverTrackSupportEvidence.sensor_type.__set__
_EV_SET_OO = ObserverTrackSupportEvidence.observation_ordinal.__set__
_EV_SET_OT = ObserverTrackSupportEvidence.observation_time_s.__set__
_EV_SET_NP = ObserverTrackSupportEvidence.native_period.__set__
_EV_SET_NR = ObserverTrackSupportEvidence.native_phase_residue.__set__
_EV_SET_ND = ObserverTrackSupportEvidence.native_due_ordinal.__set__
_EV_SET_PO = ObserverTrackSupportEvidence.projection_ordinal.__set__
_EV_SET_PT = ObserverTrackSupportEvidence.projection_time_s.__set__
_EV_SET_POS = ObserverTrackSupportEvidence.position_m.__set__
_EV_SET_VEL = ObserverTrackSupportEvidence.velocity_mps.__set__
_EV_SET_COV = ObserverTrackSupportEvidence.covariance.__set__


def _detach_observer_track_supports(
    supports: tuple[ObserverTrackSupportState, ...],
) -> tuple[ObserverTrackSupportState, ...]:
    """Detach an immutable tuple of support records without generic copy.deepcopy."""
    if not supports:
        return ()
    t = type
    str_ = str
    int_ = int
    flt = float
    tup = tuple
    sup_cls = ObserverTrackSupportState
    id_cls = ObserverTrackSupportIdentity
    att_cls = TacticalAttachmentIdentity
    st_cls = SensorType
    new_obj = _NEW_OBJ
    att_s_side = _ATT_SET_SIDE
    att_s_obs = _ATT_SET_OBS
    att_s_idx = _ATT_SET_IDX
    att_s_sen = _ATT_SET_SEN
    att_s_role = _ATT_SET_ROLE
    id_s_att = _ID_SET_ATT
    id_s_tgt = _ID_SET_TGT
    sup_s_ident = _SUP_SET_IDENT
    sup_s_ftid = _SUP_SET_FTID
    sup_s_st = _SUP_SET_ST
    sup_s_oo = _SUP_SET_OO
    sup_s_ot = _SUP_SET_OT
    sup_s_np = _SUP_SET_NP
    sup_s_nr = _SUP_SET_NR
    sup_s_nd = _SUP_SET_ND
    sup_s_pos = _SUP_SET_POS
    sup_s_vel = _SUP_SET_VEL
    sup_s_cov = _SUP_SET_COV
    sup_cache: dict[int, tuple[ObserverTrackSupportState, ObserverTrackSupportState]] = {}
    sup_cache_get = sup_cache.get
    id_cache: dict[int, tuple[ObserverTrackSupportIdentity, ObserverTrackSupportIdentity]] = {}
    id_cache_get = id_cache.get
    att_cache: dict[int, tuple[TacticalAttachmentIdentity, TacticalAttachmentIdentity]] = {}
    att_cache_get = att_cache.get
    result: list[ObserverTrackSupportState] = []
    append = result.append
    for support in supports:
        sup_id = id(support)
        cached_sup = sup_cache_get(sup_id)
        if cached_sup is not None and cached_sup[0] is support:
            append(cached_sup[1])
            continue
        if t(support) is not sup_cls:
            return copy.deepcopy(supports)
        ident = support.identity
        if t(ident) is not id_cls:
            return copy.deepcopy(supports)
        ident_id = id(ident)
        cached_ident = id_cache_get(ident_id)
        if cached_ident is not None and cached_ident[0] is ident:
            detached_ident = cached_ident[1]
        else:
            att = ident.attachment_identity
            if t(att) is not att_cls:
                return copy.deepcopy(supports)
            att_id = id(att)
            cached_att = att_cache_get(att_id)
            if cached_att is not None and cached_att[0] is att:
                detached_att = cached_att[1]
            else:
                a_side = att.reporting_side
                a_obs = att.observer_unit_id
                a_idx = att.source_equipment_index
                a_sen = att.sensor_id
                a_role = att.modeled_role
                if not (
                    t(a_side) is str_
                    and t(a_obs) is str_
                    and t(a_idx) is int_
                    and t(a_sen) is str_
                    and t(a_role) is str_
                ):
                    return copy.deepcopy(supports)
                detached_att = new_obj(att_cls)
                att_s_side(detached_att, a_side)
                att_s_obs(detached_att, a_obs)
                att_s_idx(detached_att, a_idx)
                att_s_sen(detached_att, a_sen)
                att_s_role(detached_att, a_role)
                att_cache[att_id] = (att, detached_att)
            tid = ident.target_id
            if t(tid) is not str_:
                return copy.deepcopy(supports)
            detached_ident = new_obj(id_cls)
            id_s_att(detached_ident, detached_att)
            id_s_tgt(detached_ident, tid)
            id_cache[ident_id] = (ident, detached_ident)
        ftid = support.fusion_track_id
        st = support.sensor_type
        obs_ord = support.observation_ordinal
        obs_time = support.observation_time_s
        n_per = support.native_period
        n_res = support.native_phase_residue
        n_due = support.native_due_ordinal
        pos = support.position_m
        vel = support.velocity_mps
        cov = support.covariance
        if not (
            t(ftid) is str_
            and t(st) is st_cls
            and t(obs_ord) is int_
            and t(obs_time) is flt
            and t(n_per) is int_
            and t(n_res) is int_
            and t(n_due) is int_
            and t(pos) is tup
            and t(vel) is tup
            and t(cov) is tup
        ):
            return copy.deepcopy(supports)
        try:
            p0, p1 = pos
            v0, v1 = vel
            r0, r1, r2, r3 = cov
            if t(r0) is not tup or t(r1) is not tup or t(r2) is not tup or t(r3) is not tup:
                return copy.deepcopy(supports)
            a00, a01, a02, a03 = r0
            a10, a11, a12, a13 = r1
            a20, a21, a22, a23 = r2
            a30, a31, a32, a33 = r3
        except ValueError:
            return copy.deepcopy(supports)
        if not (
            t(p0) is flt
            and t(p1) is flt
            and t(v0) is flt
            and t(v1) is flt
            and t(a00) is flt
            and t(a01) is flt
            and t(a02) is flt
            and t(a03) is flt
            and t(a10) is flt
            and t(a11) is flt
            and t(a12) is flt
            and t(a13) is flt
            and t(a20) is flt
            and t(a21) is flt
            and t(a22) is flt
            and t(a23) is flt
            and t(a30) is flt
            and t(a31) is flt
            and t(a32) is flt
            and t(a33) is flt
        ):
            return copy.deepcopy(supports)
        detached_sup = new_obj(sup_cls)
        sup_s_ident(detached_sup, detached_ident)
        sup_s_ftid(detached_sup, ftid)
        sup_s_st(detached_sup, st)
        sup_s_oo(detached_sup, obs_ord)
        sup_s_ot(detached_sup, obs_time)
        sup_s_np(detached_sup, n_per)
        sup_s_nr(detached_sup, n_res)
        sup_s_nd(detached_sup, n_due)
        sup_s_pos(detached_sup, pos)
        sup_s_vel(detached_sup, vel)
        sup_s_cov(detached_sup, cov)
        sup_cache[sup_id] = (support, detached_sup)
        append(detached_sup)
    return tup(result)


def _observer_track_supports_fingerprint(
    supports: tuple[ObserverTrackSupportState, ...],
) -> str:
    """Compute a live tamper-sensitive SHA-256 over canonical support records."""
    if not supports:
        return hashlib.sha256(b"").hexdigest()
    t = type
    str_ = str
    int_ = int
    flt = float
    tup = tuple
    sup_cls = ObserverTrackSupportState
    id_cls = ObserverTrackSupportIdentity
    att_cls = TacticalAttachmentIdentity
    st_cls = SensorType
    st_name_bytes = _SENSOR_TYPE_NAME_BYTES
    pack_4q_21d = _PACK_4Q_21D
    pack_u32 = struct.Struct("<I").pack
    struct_err = struct.error
    att_prefix_cache: dict[int, tuple[TacticalAttachmentIdentity, bytes]] = {}
    att_get = att_prefix_cache.get
    prev_att: TacticalAttachmentIdentity | None = None
    prev_att_bytes = b""
    str_b_cache: dict[str, bytes] = {}
    str_b_get = str_b_cache.get
    parts: list[bytes] = []
    append = parts.append
    for support in supports:
        if t(support) is not sup_cls:
            raise ValueError("support must be an ObserverTrackSupportState")
        ident = support.identity
        att = ident.attachment_identity if t(ident) is id_cls else None
        st = support.sensor_type
        pos = support.position_m
        vel = support.velocity_mps
        cov = support.covariance
        obs_t = support.observation_time_s
        obs_ord = support.observation_ordinal
        n_per = support.native_period
        n_res = support.native_phase_residue
        n_due = support.native_due_ordinal
        ftid = support.fusion_track_id
        if (
            att is not None
            and t(att) is att_cls
            and t(ident.target_id) is str_
            and t(ftid) is str_
            and t(st) is st_cls
            and t(obs_ord) is int_
            and t(obs_t) is flt
            and t(n_per) is int_
            and t(n_res) is int_
            and t(n_due) is int_
            and t(pos) is tup
            and t(vel) is tup
            and t(cov) is tup
        ):
            try:
                p0, p1 = pos
                v0, v1 = vel
                r0, r1, r2, r3 = cov
                if t(r0) is tup and t(r1) is tup and t(r2) is tup and t(r3) is tup:
                    a00, a01, a02, a03 = r0
                    a10, a11, a12, a13 = r1
                    a20, a21, a22, a23 = r2
                    a30, a31, a32, a33 = r3
                    if (
                        t(p0) is flt
                        and t(p1) is flt
                        and t(v0) is flt
                        and t(v1) is flt
                        and t(a00) is flt
                        and t(a01) is flt
                        and t(a02) is flt
                        and t(a03) is flt
                        and t(a10) is flt
                        and t(a11) is flt
                        and t(a12) is flt
                        and t(a13) is flt
                        and t(a20) is flt
                        and t(a21) is flt
                        and t(a22) is flt
                        and t(a23) is flt
                        and t(a30) is flt
                        and t(a31) is flt
                        and t(a32) is flt
                        and t(a33) is flt
                        and (
                            obs_t
                            + p0
                            + p1
                            + v0
                            + v1
                            + a00
                            + a01
                            + a02
                            + a03
                            + a10
                            + a11
                            + a12
                            + a13
                            + a20
                            + a21
                            + a22
                            + a23
                            + a30
                            + a31
                            + a32
                            + a33
                        )
                        * 0.0
                        == 0.0
                    ):
                        if att is prev_att:
                            att_bytes = prev_att_bytes
                        else:
                            att_id = id(att)
                            cached_att = att_get(att_id)
                            if cached_att is not None and cached_att[0] is att:
                                att_bytes = cached_att[1]
                            else:
                                a_side = att.reporting_side
                                a_obs = att.observer_unit_id
                                a_idx = att.source_equipment_index
                                a_sen = att.sensor_id
                                a_role = att.modeled_role
                                if (
                                    t(a_side) is str_
                                    and t(a_obs) is str_
                                    and t(a_idx) is int_
                                    and t(a_sen) is str_
                                    and t(a_role) is str_
                                ):
                                    att_bytes = f"S|{a_side!r}|{a_obs!r}|{a_idx}|{a_sen!r}|{a_role!r}|".encode(
                                        "utf-8",
                                    )
                                    att_prefix_cache[att_id] = (att, att_bytes)
                                else:
                                    att_bytes = b""
                            if att_bytes:
                                prev_att = att
                                prev_att_bytes = att_bytes
                        if att_bytes:
                            packed = pack_4q_21d(
                                obs_ord,
                                n_per,
                                n_res,
                                n_due,
                                obs_t,
                                p0,
                                p1,
                                v0,
                                v1,
                                a00,
                                a01,
                                a02,
                                a03,
                                a10,
                                a11,
                                a12,
                                a13,
                                a20,
                                a21,
                                a22,
                                a23,
                                a30,
                                a31,
                                a32,
                                a33,
                            )
                            tid = ident.target_id
                            tid_b = str_b_get(tid)
                            if tid_b is None:
                                raw_tid = tid.encode("utf-8")
                                tid_b = pack_u32(len(raw_tid)) + raw_tid
                                str_b_cache[tid] = tid_b
                            ftid_b = str_b_get(ftid)
                            if ftid_b is None:
                                raw_ftid = ftid.encode("utf-8")
                                ftid_b = pack_u32(len(raw_ftid)) + raw_ftid
                                str_b_cache[ftid] = ftid_b
                            append(att_bytes + tid_b + ftid_b + st_name_bytes[st] + packed)
                            continue
            except (ValueError, struct_err, UnicodeEncodeError):
                pass
        append(b"F:")
        append(
            json.dumps(
                _record_to_state(support),
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        append(b";")
    return hashlib.sha256(b"".join(parts)).hexdigest()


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
