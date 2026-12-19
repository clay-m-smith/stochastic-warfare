"""Deterministic, transactional sensor-readiness cadence.

The scheduler owns attachment-level native and level-of-detail readiness.  A
complete reporting-side roster is staged for one global fog-of-war interval,
then committed only after every side has completed its observation work.
Staging is deliberately free of sensor and target behavior: an admitted sweep
consumes readiness even when target selection subsequently produces no targets.
"""

from __future__ import annotations

import copy
import hashlib
import json
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any


CADENCE_SCHEMA_VERSION = 2
_U64_MAX = (1 << 64) - 1
_VERIFIED_ASCII_IDS: set[str] = set()
_NEW_OBJ = object.__new__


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


def _require_positive_period(value: object, *, label: str) -> int:
    period = _require_u64(value, label=label)
    if period == 0:
        raise ValueError(f"{label} must be positive")
    return period


def _require_bool(value: object, *, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a boolean")
    return value


def _checked_add(left: int, right: int, *, label: str) -> int:
    result = left + right
    if result > _U64_MAX:
        raise ValueError(f"{label} exceeds the unsigned 64-bit bound")
    return result


def _require_sha256(value: object, *, label: str) -> str:
    if type(value) is not str or len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{label} must be a lowercase SHA-256 digest")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalObserverIdentity:
    """Exact reporting-side observer identity used by LOD promotions."""

    reporting_side: str
    observer_unit_id: str

    def __post_init__(self) -> None:
        v = _VERIFIED_ASCII_IDS
        rs = self.reporting_side
        if type(rs) is not str or rs not in v:
            if type(rs) is str and rs and rs.isascii() and rs[0] > " " and rs[-1] > " ":
                if len(v) < 200_000:
                    v.add(rs)
            else:
                _require_identifier(rs, label="observer reporting_side")
        oid = self.observer_unit_id
        if type(oid) is not str or oid not in v:
            if type(oid) is str and oid and oid.isascii() and oid[0] > " " and oid[-1] > " ":
                if len(v) < 200_000:
                    v.add(oid)
            else:
                _require_identifier(oid, label="observer observer_unit_id")

    def sort_key(self) -> tuple[bytes, bytes]:
        """Return the canonical UTF-8 byte order."""
        return (
            self.reporting_side.encode("utf-8"),
            self.observer_unit_id.encode("utf-8"),
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> TacticalObserverIdentity:
        """Detach this frozen scalar leaf without generic reconstruction."""
        prior = memo.get(id(self))
        if prior is not None:
            return prior
        detached = object.__new__(type(self))
        memo[id(self)] = detached
        reporting_side = self.reporting_side
        object.__setattr__(
            detached,
            "reporting_side",
            reporting_side if type(reporting_side) is str else copy.deepcopy(reporting_side, memo),
        )
        observer_unit_id = self.observer_unit_id
        object.__setattr__(
            detached,
            "observer_unit_id",
            observer_unit_id if type(observer_unit_id) is str else copy.deepcopy(observer_unit_id, memo),
        )
        return detached


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalAttachmentIdentity:
    """Complete identity of one runtime sensor attachment."""

    reporting_side: str
    observer_unit_id: str
    source_equipment_index: int
    sensor_id: str
    modeled_role: str

    def __post_init__(self) -> None:
        v = _VERIFIED_ASCII_IDS
        rs = self.reporting_side
        if type(rs) is not str or rs not in v:
            if type(rs) is str and rs and rs.isascii() and rs[0] > " " and rs[-1] > " ":
                if len(v) < 200_000:
                    v.add(rs)
            else:
                _require_identifier(rs, label="attachment reporting_side")
        oid = self.observer_unit_id
        if type(oid) is not str or oid not in v:
            if type(oid) is str and oid and oid.isascii() and oid[0] > " " and oid[-1] > " ":
                if len(v) < 200_000:
                    v.add(oid)
            else:
                _require_identifier(oid, label="attachment observer_unit_id")
        idx = self.source_equipment_index
        if type(idx) is not int or not 0 <= idx <= _U64_MAX:
            _require_u64(idx, label="attachment source_equipment_index")
        sid = self.sensor_id
        if type(sid) is not str or sid not in v:
            if type(sid) is str and sid and sid.isascii() and sid[0] > " " and sid[-1] > " ":
                if len(v) < 200_000:
                    v.add(sid)
            else:
                _require_identifier(sid, label="attachment sensor_id")
        role = self.modeled_role
        if type(role) is not str or role not in v:
            if type(role) is str and role and role.isascii() and role[0] > " " and role[-1] > " ":
                if len(v) < 200_000:
                    v.add(role)
            else:
                _require_identifier(role, label="attachment modeled_role")

    @property
    def observer(self) -> TacticalObserverIdentity:
        """Return the attachment's reporting-side observer identity."""
        return TacticalObserverIdentity(
            reporting_side=self.reporting_side,
            observer_unit_id=self.observer_unit_id,
        )

    def sort_key(self) -> tuple[bytes, bytes, int, bytes, bytes]:
        """Return the canonical complete-roster order."""
        return (
            self.reporting_side.encode("utf-8"),
            self.observer_unit_id.encode("utf-8"),
            self.source_equipment_index,
            self.sensor_id.encode("utf-8"),
            self.modeled_role.encode("utf-8"),
        )

    def _order_key(self) -> tuple[str, str, int, str, str]:
        """Return canonical UTF-8-equivalent order without per-call byte encoding."""
        return (
            self.reporting_side,
            self.observer_unit_id,
            self.source_equipment_index,
            self.sensor_id,
            self.modeled_role,
        )

    def get_state(self) -> dict[str, Any]:
        """Return the exact JSON-compatible identity state."""
        return {
            "reporting_side": self.reporting_side,
            "observer_unit_id": self.observer_unit_id,
            "source_equipment_index": self.source_equipment_index,
            "sensor_id": self.sensor_id,
            "modeled_role": self.modeled_role,
        }

    def __deepcopy__(self, memo: dict[int, Any]) -> TacticalAttachmentIdentity:
        """Detach this frozen scalar leaf without generic reconstruction."""
        prior = memo.get(id(self))
        if prior is not None:
            return prior
        detached = object.__new__(type(self))
        memo[id(self)] = detached
        reporting_side = self.reporting_side
        object.__setattr__(
            detached,
            "reporting_side",
            reporting_side if type(reporting_side) is str else copy.deepcopy(reporting_side, memo),
        )
        observer_unit_id = self.observer_unit_id
        object.__setattr__(
            detached,
            "observer_unit_id",
            observer_unit_id if type(observer_unit_id) is str else copy.deepcopy(observer_unit_id, memo),
        )
        source_equipment_index = self.source_equipment_index
        object.__setattr__(
            detached,
            "source_equipment_index",
            (
                source_equipment_index
                if type(source_equipment_index) is int
                else copy.deepcopy(source_equipment_index, memo)
            ),
        )
        sensor_id = self.sensor_id
        object.__setattr__(
            detached,
            "sensor_id",
            sensor_id if type(sensor_id) is str else copy.deepcopy(sensor_id, memo),
        )
        modeled_role = self.modeled_role
        object.__setattr__(
            detached,
            "modeled_role",
            modeled_role if type(modeled_role) is str else copy.deepcopy(modeled_role, memo),
        )
        return detached


@dataclass(frozen=True, slots=True, kw_only=True)
class _NativePhaseGroupKey:
    """Typed identity of one independent native-cadence phase group."""

    reporting_side: str
    sensor_id: str
    modeled_role: str
    native_period: int

    def __post_init__(self) -> None:
        _require_identifier(self.reporting_side, label="native phase group reporting_side")
        _require_identifier(self.sensor_id, label="native phase group sensor_id")
        _require_identifier(self.modeled_role, label="native phase group modeled_role")
        _require_positive_period(self.native_period, label="native phase group native_period")

    def sort_key(self) -> tuple[bytes, bytes, bytes, int]:
        return (
            self.reporting_side.encode("utf-8"),
            self.sensor_id.encode("utf-8"),
            self.modeled_role.encode("utf-8"),
            self.native_period,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalNativePhaseAssignment:
    """Immutable native-cadence phase assignment for one exact attachment."""

    identity: TacticalAttachmentIdentity
    native_period: int
    native_assignment_ordinal: int
    native_phase_residue: int

    def __post_init__(self) -> None:
        if type(self.identity) is not TacticalAttachmentIdentity:
            raise ValueError(
                "native phase assignment identity must be a TacticalAttachmentIdentity",
            )
        period = self.native_period
        if type(period) is not int or not 0 < period <= _U64_MAX:
            _require_positive_period(period, label="native phase assignment native_period")
        ordinal = self.native_assignment_ordinal
        if type(ordinal) is not int or not 0 <= ordinal <= _U64_MAX:
            _require_u64(ordinal, label="native phase assignment ordinal")
        residue = self.native_phase_residue
        if type(residue) is not int or not 0 <= residue <= _U64_MAX:
            _require_u64(residue, label="native phase assignment residue")
        if residue >= period:
            raise ValueError("native phase assignment residue must be below its period")
        if residue != (ordinal % period):
            raise ValueError(
                "native phase assignment residue must equal ordinal modulo period",
            )

    @property
    def group(self) -> _NativePhaseGroupKey:
        return _NativePhaseGroupKey(
            reporting_side=self.identity.reporting_side,
            sensor_id=self.identity.sensor_id,
            modeled_role=self.identity.modeled_role,
            native_period=self.native_period,
        )

    def sort_key(
        self,
    ) -> tuple[tuple[bytes, bytes, bytes, int], int, tuple[bytes, bytes, int, bytes, bytes]]:
        return (
            self.group.sort_key(),
            self.native_assignment_ordinal,
            self.identity.sort_key(),
        )

    def get_state(self) -> dict[str, Any]:
        return {
            "identity": self.identity.get_state(),
            "native_period": self.native_period,
            "native_assignment_ordinal": self.native_assignment_ordinal,
            "native_phase_residue": self.native_phase_residue,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalCadenceAttachment:
    """One complete-roster cadence request for the current interval."""

    identity: TacticalAttachmentIdentity
    native_period: int
    lod_period: int
    operational: bool

    def __post_init__(self) -> None:
        if type(self.identity) is not TacticalAttachmentIdentity:
            raise ValueError(
                "cadence attachment identity must be a TacticalAttachmentIdentity",
            )
        if type(self.native_period) is not int or not 0 < self.native_period <= _U64_MAX:
            _require_positive_period(self.native_period, label="cadence native_period")
        if type(self.lod_period) is not int or not 0 < self.lod_period <= _U64_MAX:
            _require_positive_period(self.lod_period, label="cadence lod_period")
        if type(self.operational) is not bool:
            _require_bool(self.operational, label="cadence operational")


class TacticalCadenceDisposition(str, Enum):
    """Exact attachment disposition for one staged interval."""

    ADMITTED = "admitted"
    OFFLINE = "offline"
    DEFERRED_NATIVE = "deferred_native"
    DEFERRED_LOD = "deferred_lod"
    DEFERRED_BOTH = "deferred_both"


class TacticalCadenceRecoveryAxis(str, Enum):
    """Readiness axis whose pending deferral was closed by an admission."""

    NATIVE = "native"
    LOD = "lod"


_RECOVERY_AXIS_ORDER = MappingProxyType(
    {
        TacticalCadenceRecoveryAxis.NATIVE: 0,
        TacticalCadenceRecoveryAxis.LOD: 1,
    },
)


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalCadenceRecovery:
    """One exact-identity recovery nested in its cadence decision."""

    axis: TacticalCadenceRecoveryAxis
    deferral_ordinal: int
    admission_ordinal: int
    deferral_period: int

    def __post_init__(self) -> None:
        if type(self.axis) is not TacticalCadenceRecoveryAxis:
            raise ValueError(
                "cadence recovery axis must be a TacticalCadenceRecoveryAxis",
            )
        if type(self.deferral_ordinal) is not int or not 0 <= self.deferral_ordinal <= _U64_MAX:
            _require_u64(self.deferral_ordinal, label="cadence recovery deferral_ordinal")
        if type(self.admission_ordinal) is not int or not 0 <= self.admission_ordinal <= _U64_MAX:
            _require_u64(self.admission_ordinal, label="cadence recovery admission_ordinal")
        if type(self.deferral_period) is not int or not 0 < self.deferral_period <= _U64_MAX:
            _require_positive_period(self.deferral_period, label="cadence recovery deferral_period")
        if self.deferral_ordinal >= self.admission_ordinal:
            raise ValueError(
                "cadence recovery deferral must precede its admission",
            )

    def sort_key(self) -> int:
        """Return the canonical native-before-LOD axis order."""
        return _RECOVERY_AXIS_ORDER[self.axis]

    def get_state(self) -> dict[str, Any]:
        """Return the exact JSON-compatible transient event state."""
        return {
            "axis": self.axis.value,
            "deferral_ordinal": self.deferral_ordinal,
            "admission_ordinal": self.admission_ordinal,
            "deferral_period": self.deferral_period,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalCadenceDecision:
    """Immutable admission instruction for one attachment sweep."""

    identity: TacticalAttachmentIdentity
    native_period: int
    native_assignment_ordinal: int
    native_phase_residue: int
    lod_period: int
    native_ready: bool
    lod_ready: bool
    operational: bool
    admitted: bool
    first_cycle: bool
    disposition: TacticalCadenceDisposition
    recoveries: tuple[TacticalCadenceRecovery, ...] = ()

    def __post_init__(self) -> None:
        if type(self.identity) is not TacticalAttachmentIdentity:
            raise ValueError(
                "cadence decision identity must be a TacticalAttachmentIdentity",
            )
        native_period = self.native_period
        if type(native_period) is not int or not 0 < native_period <= _U64_MAX:
            _require_positive_period(native_period, label="cadence decision native_period")
        assignment_ordinal = self.native_assignment_ordinal
        if type(assignment_ordinal) is not int or not 0 <= assignment_ordinal <= _U64_MAX:
            _require_u64(assignment_ordinal, label="cadence decision native_assignment_ordinal")
        phase_residue = self.native_phase_residue
        if type(phase_residue) is not int or not 0 <= phase_residue <= _U64_MAX:
            _require_u64(phase_residue, label="cadence decision native_phase_residue")
        if phase_residue >= native_period:
            raise ValueError("cadence decision native phase residue exceeds its period")
        if phase_residue != assignment_ordinal % native_period:
            raise ValueError("cadence decision native phase assignment is inconsistent")
        lod_period = self.lod_period
        if type(lod_period) is not int or not 0 < lod_period <= _U64_MAX:
            _require_positive_period(lod_period, label="cadence decision lod_period")
        native_ready = self.native_ready
        lod_ready = self.lod_ready
        operational = self.operational
        admitted = self.admitted
        first_cycle = self.first_cycle
        if type(native_ready) is not bool:
            _require_bool(native_ready, label="cadence decision native_ready")
        if type(lod_ready) is not bool:
            _require_bool(lod_ready, label="cadence decision lod_ready")
        if type(operational) is not bool:
            _require_bool(operational, label="cadence decision operational")
        if type(admitted) is not bool:
            _require_bool(admitted, label="cadence decision admitted")
        if type(first_cycle) is not bool:
            _require_bool(first_cycle, label="cadence decision first_cycle")
        disp = self.disposition
        if type(disp) is not TacticalCadenceDisposition and not isinstance(disp, TacticalCadenceDisposition):
            raise ValueError(
                "cadence decision disposition must be a TacticalCadenceDisposition",
            )
        if not operational:
            expected = TacticalCadenceDisposition.OFFLINE
        elif native_ready and lod_ready:
            expected = TacticalCadenceDisposition.ADMITTED
        elif not native_ready and not lod_ready:
            expected = TacticalCadenceDisposition.DEFERRED_BOTH
        elif not native_ready:
            expected = TacticalCadenceDisposition.DEFERRED_NATIVE
        else:
            expected = TacticalCadenceDisposition.DEFERRED_LOD
        if disp is not expected:
            raise ValueError("cadence decision disposition is inconsistent")
        if admitted is not (expected is TacticalCadenceDisposition.ADMITTED):
            raise ValueError("cadence decision admitted flag is inconsistent")
        recoveries = self.recoveries
        if type(recoveries) is not tuple:
            raise ValueError(
                "cadence decision recoveries must be a tuple of TacticalCadenceRecovery",
            )
        if recoveries:
            if any(type(recovery) is not TacticalCadenceRecovery for recovery in recoveries):
                raise ValueError(
                    "cadence decision recoveries must be a tuple of TacticalCadenceRecovery",
                )
            axes = tuple(recovery.axis for recovery in recoveries)
            canonical_axes = tuple(sorted(axes, key=_RECOVERY_AXIS_ORDER.__getitem__))
            if axes != canonical_axes or len(set(axes)) != len(axes):
                raise ValueError(
                    "cadence decision recoveries must contain at most one event per axis in canonical order",
                )
            if not admitted or not operational or first_cycle:
                raise ValueError(
                    "cadence decision recoveries require a later operational admission",
                )
            for recovery in recoveries:
                if recovery.axis is TacticalCadenceRecoveryAxis.NATIVE and recovery.deferral_period != native_period:
                    raise ValueError(
                        "native cadence recovery origin period must equal the decision native period",
                    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TacticalCadenceAttachmentState:
    """Complete committed or staged readiness state for one attachment."""

    identity: TacticalAttachmentIdentity
    native_period: int
    native_assignment_ordinal: int
    native_phase_residue: int
    last_admission_ordinal: int | None
    native_next_due: int
    native_pending_ready: bool
    lod_next_due: int
    lod_pending_ready: bool
    current_lod_period: int
    native_deferrals: int = 0
    lod_deferrals: int = 0
    native_recovery_admissions: int = 0
    lod_recovery_admissions: int = 0
    native_pending_deferral_ordinal: int | None = None
    lod_pending_deferral_ordinal: int | None = None
    native_last_recovered_deferral_ordinal: int | None = None
    native_last_recovery_ordinal: int | None = None
    lod_last_recovered_deferral_ordinal: int | None = None
    lod_last_recovery_ordinal: int | None = None
    lod_pending_deferral_period: int | None = None
    lod_last_recovered_deferral_period: int | None = None

    def __post_init__(self) -> None:
        t = type
        int_ = int
        bool_ = bool
        u64_max = _U64_MAX
        if t(self.identity) is not TacticalAttachmentIdentity:
            raise ValueError(
                "cadence state identity must be a TacticalAttachmentIdentity",
            )
        native_period = self.native_period
        if t(native_period) is not int_ or not 0 < native_period <= u64_max:
            _require_positive_period(native_period, label="cadence state native_period")
        native_assignment_ordinal = self.native_assignment_ordinal
        if t(native_assignment_ordinal) is not int_ or not 0 <= native_assignment_ordinal <= u64_max:
            _require_u64(native_assignment_ordinal, label="cadence state native_assignment_ordinal")
        native_phase_residue = self.native_phase_residue
        if t(native_phase_residue) is not int_ or not 0 <= native_phase_residue <= u64_max:
            _require_u64(native_phase_residue, label="cadence state native_phase_residue")
        if native_phase_residue >= native_period:
            raise ValueError("cadence state native phase residue exceeds its period")
        if native_phase_residue != (native_assignment_ordinal % native_period):
            raise ValueError("cadence state native phase assignment is inconsistent")
        last_adm = self.last_admission_ordinal
        if last_adm is not None and (t(last_adm) is not int_ or not 0 <= last_adm <= u64_max):
            _require_u64(last_adm, label="cadence state last_admission_ordinal")
        native_next_due = self.native_next_due
        if t(native_next_due) is not int_ or not 0 <= native_next_due <= u64_max:
            _require_u64(native_next_due, label="cadence state native_next_due")
        if t(self.native_pending_ready) is not bool_:
            _require_bool(self.native_pending_ready, label="cadence state native_pending_ready")
        lod_next_due = self.lod_next_due
        if t(lod_next_due) is not int_ or not 0 <= lod_next_due <= u64_max:
            _require_u64(lod_next_due, label="cadence state lod_next_due")
        if t(self.lod_pending_ready) is not bool_:
            _require_bool(self.lod_pending_ready, label="cadence state lod_pending_ready")
        current_lod_period = self.current_lod_period
        if t(current_lod_period) is not int_ or not 0 < current_lod_period <= u64_max:
            _require_positive_period(current_lod_period, label="cadence state current_lod_period")
        n_def = self.native_deferrals
        if t(n_def) is not int_ or not 0 <= n_def <= u64_max:
            _require_u64(n_def, label="cadence state native_deferrals")
        l_def = self.lod_deferrals
        if t(l_def) is not int_ or not 0 <= l_def <= u64_max:
            _require_u64(l_def, label="cadence state lod_deferrals")
        n_rec = self.native_recovery_admissions
        if t(n_rec) is not int_ or not 0 <= n_rec <= u64_max:
            _require_u64(n_rec, label="cadence state native_recovery_admissions")
        l_rec = self.lod_recovery_admissions
        if t(l_rec) is not int_ or not 0 <= l_rec <= u64_max:
            _require_u64(l_rec, label="cadence state lod_recovery_admissions")
        n_pend_def = self.native_pending_deferral_ordinal
        if n_pend_def is not None and (t(n_pend_def) is not int_ or not 0 <= n_pend_def <= u64_max):
            _require_u64(n_pend_def, label="cadence state native_pending_deferral_ordinal")
        l_pend_def = self.lod_pending_deferral_ordinal
        if l_pend_def is not None and (t(l_pend_def) is not int_ or not 0 <= l_pend_def <= u64_max):
            _require_u64(l_pend_def, label="cadence state lod_pending_deferral_ordinal")
        n_last_def = self.native_last_recovered_deferral_ordinal
        if n_last_def is not None and (t(n_last_def) is not int_ or not 0 <= n_last_def <= u64_max):
            _require_u64(n_last_def, label="cadence state native_last_recovered_deferral_ordinal")
        n_last_rec = self.native_last_recovery_ordinal
        if n_last_rec is not None and (t(n_last_rec) is not int_ or not 0 <= n_last_rec <= u64_max):
            _require_u64(n_last_rec, label="cadence state native_last_recovery_ordinal")
        l_last_def = self.lod_last_recovered_deferral_ordinal
        if l_last_def is not None and (t(l_last_def) is not int_ or not 0 <= l_last_def <= u64_max):
            _require_u64(l_last_def, label="cadence state lod_last_recovered_deferral_ordinal")
        l_last_rec = self.lod_last_recovery_ordinal
        if l_last_rec is not None and (t(l_last_rec) is not int_ or not 0 <= l_last_rec <= u64_max):
            _require_u64(l_last_rec, label="cadence state lod_last_recovery_ordinal")
        l_pend_per = self.lod_pending_deferral_period
        if l_pend_per is not None and (t(l_pend_per) is not int_ or not 0 < l_pend_per <= u64_max):
            _require_positive_period(l_pend_per, label="cadence state lod_pending_deferral_period")
        l_last_per = self.lod_last_recovered_deferral_period
        if l_last_per is not None and (t(l_last_per) is not int_ or not 0 < l_last_per <= u64_max):
            _require_positive_period(l_last_per, label="cadence state lod_last_recovered_deferral_period")

        if (
            n_def != 0
            or n_rec != 0
            or n_pend_def is not None
            or n_last_def is not None
            or n_last_rec is not None
        ):
            self._validate_recovery_history(
                axis="native",
                deferrals=n_def,
                recoveries=n_rec,
                pending_deferral=n_pend_def,
                last_recovered_deferral=n_last_def,
                last_recovery=n_last_rec,
            )
        if (
            l_def != 0
            or l_rec != 0
            or l_pend_def is not None
            or l_last_def is not None
            or l_last_rec is not None
        ):
            self._validate_recovery_history(
                axis="LOD",
                deferrals=l_def,
                recoveries=l_rec,
                pending_deferral=l_pend_def,
                last_recovered_deferral=l_last_def,
                last_recovery=l_last_rec,
            )
        if (l_pend_per is None) is not (l_pend_def is None):
            raise ValueError(
                "cadence state LOD pending deferral period and ordinal must coexist",
            )
        if (l_last_per is None) is not (l_rec == 0):
            raise ValueError(
                "cadence state LOD last recovered period must exist exactly when recovery count is nonzero",
            )

    def _validate_recovery_history(
        self,
        *,
        axis: str,
        deferrals: int,
        recoveries: int,
        pending_deferral: int | None,
        last_recovered_deferral: int | None,
        last_recovery: int | None,
    ) -> None:
        if recoveries > deferrals:
            raise ValueError(
                f"cadence state {axis} recoveries cannot exceed deferrals",
            )
        if pending_deferral is not None and deferrals <= recoveries:
            raise ValueError(
                f"cadence state {axis} recovery pending requires an unrecovered deferral",
            )
        if pending_deferral is not None and self.last_admission_ordinal is None:
            raise ValueError(
                f"cadence state {axis} pending deferral requires a prior admission",
            )
        if (
            pending_deferral is not None
            and self.last_admission_ordinal is not None
            and pending_deferral <= self.last_admission_ordinal
        ):
            raise ValueError(
                f"cadence state {axis} pending deferral must follow the last admission",
            )
        if deferrals > 0 and recoveries == 0 and pending_deferral is None:
            raise ValueError(
                f"cadence state {axis} unrecovered history requires a pending deferral origin",
            )
        if (last_recovered_deferral is None) is not (recoveries == 0) or (
            (last_recovery is None) is not (recoveries == 0)
        ):
            raise ValueError(
                f"cadence state {axis} last recovery pair must exist exactly when recovery count is nonzero",
            )
        if (
            last_recovered_deferral is not None
            and last_recovery is not None
            and last_recovered_deferral >= last_recovery
        ):
            raise ValueError(
                f"cadence state {axis} recovered deferral must precede its recovery admission",
            )
        if pending_deferral is not None and last_recovery is not None and pending_deferral <= last_recovery:
            raise ValueError(
                f"cadence state {axis} pending deferral must follow the last recovery admission",
            )
        if last_recovery is not None and (
            self.last_admission_ordinal is None or last_recovery > self.last_admission_ordinal
        ):
            raise ValueError(
                f"cadence state {axis} last recovery cannot follow the last admission",
            )

    def get_state(self) -> dict[str, Any]:
        """Return the exact JSON-compatible attachment state."""
        return {
            "identity": self.identity.get_state(),
            "native_period": self.native_period,
            "native_assignment_ordinal": self.native_assignment_ordinal,
            "native_phase_residue": self.native_phase_residue,
            "last_admission_ordinal": self.last_admission_ordinal,
            "native_next_due": self.native_next_due,
            "native_pending_ready": self.native_pending_ready,
            "lod_next_due": self.lod_next_due,
            "lod_pending_ready": self.lod_pending_ready,
            "current_lod_period": self.current_lod_period,
            "native_deferrals": self.native_deferrals,
            "lod_deferrals": self.lod_deferrals,
            "native_recovery_admissions": self.native_recovery_admissions,
            "lod_recovery_admissions": self.lod_recovery_admissions,
            "native_pending_deferral_ordinal": self.native_pending_deferral_ordinal,
            "lod_pending_deferral_ordinal": self.lod_pending_deferral_ordinal,
            "native_last_recovered_deferral_ordinal": (self.native_last_recovered_deferral_ordinal),
            "native_last_recovery_ordinal": self.native_last_recovery_ordinal,
            "lod_last_recovered_deferral_ordinal": (self.lod_last_recovered_deferral_ordinal),
            "lod_last_recovery_ordinal": self.lod_last_recovery_ordinal,
            "lod_pending_deferral_period": self.lod_pending_deferral_period,
            "lod_last_recovered_deferral_period": (self.lod_last_recovered_deferral_period),
        }


@dataclass(frozen=True, slots=True)
class TacticalCadencePlan:
    """Owner-bound immutable complete-roster interval plan."""

    ordinal: int
    decisions: tuple[TacticalCadenceDecision, ...]
    witness_promoted_observers: tuple[TacticalObserverIdentity, ...]
    _staged_states: tuple[TacticalCadenceAttachmentState, ...]
    _staged_phase_assignments: tuple[TacticalNativePhaseAssignment, ...]
    _owner_token: object
    _decisions_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceDecision] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _states_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceAttachmentState] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )

    def __post_init__(self) -> None:
        _require_u64(self.ordinal, label="cadence plan ordinal")
        ordinal = self.ordinal
        decisions_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceDecision] = {}
        for decision in self.decisions:
            if type(decision) is not TacticalCadenceDecision:
                raise ValueError(
                    "cadence plan decisions must be TacticalCadenceDecision values",
                )
            if decision.recoveries and any(
                recovery.admission_ordinal != ordinal for recovery in decision.recoveries
            ):
                raise ValueError(
                    "cadence recovery admission ordinal must equal its plan ordinal",
                )
            decisions_by_identity.setdefault(decision.identity, decision)
        states_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceAttachmentState] = {}
        for state in self._staged_states:
            states_by_identity.setdefault(state.identity, state)
        object.__setattr__(self, "_decisions_by_identity", decisions_by_identity)
        object.__setattr__(self, "_states_by_identity", states_by_identity)

    @property
    def staged_states(self) -> tuple[TacticalCadenceAttachmentState, ...]:
        """Return the immutable staged complete-roster state."""
        return self._staged_states

    @property
    def phase_assignments(self) -> tuple[TacticalNativePhaseAssignment, ...]:
        """Return the complete staged registry, including retired identities."""
        return self._staged_phase_assignments

    def decision_for(
        self,
        identity: TacticalAttachmentIdentity,
    ) -> TacticalCadenceDecision:
        """Return the exact staged decision for one attachment."""
        try:
            return self._decisions_by_identity[identity]
        except TypeError:
            raise KeyError(identity) from None

    def state_for(
        self,
        identity: TacticalAttachmentIdentity,
    ) -> TacticalCadenceAttachmentState:
        """Return the exact staged next state for one attachment."""
        try:
            return self._states_by_identity[identity]
        except TypeError:
            raise KeyError(identity) from None


@dataclass(frozen=True, slots=True)
class TacticalCadenceCommitPlan:
    """Fully materialized cadence state ready for an outer atomic commit."""

    ordinal: int
    _states: Mapping[
        TacticalAttachmentIdentity,
        TacticalCadenceAttachmentState,
    ]
    _phase_assignments: Mapping[
        TacticalAttachmentIdentity,
        TacticalNativePhaseAssignment,
    ]
    _interval_plan: TacticalCadencePlan
    _owner_token: object
    _fingerprint: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_states",
            MappingProxyType(dict(self._states)),
        )
        object.__setattr__(
            self,
            "_phase_assignments",
            MappingProxyType(dict(self._phase_assignments)),
        )


@dataclass(frozen=True, slots=True)
class _TacticalCadenceCommitPayload:
    """Manager-private detached graph for one validated interval commit."""

    commit_plan: TacticalCadenceCommitPlan
    ordinal: int
    states: Mapping[
        TacticalAttachmentIdentity,
        TacticalCadenceAttachmentState,
    ]
    phase_assignments: Mapping[
        TacticalAttachmentIdentity,
        TacticalNativePhaseAssignment,
    ]


@dataclass(frozen=True, slots=True)
class TacticalCadenceRestorePlan:
    """Validated owner-bound cadence checkpoint publication."""

    schema_version: int
    committed_ordinal: int
    complete_from_tick_zero: bool
    attachment_states: tuple[TacticalCadenceAttachmentState, ...]
    phase_assignments: tuple[TacticalNativePhaseAssignment, ...]
    phase_assignments_sha256: str
    _owner_token: object
    _fingerprint: str


@dataclass(frozen=True, slots=True)
class _TacticalCadenceRestorePayload:
    """Manager-private detached graph for one validated state restore."""

    states: Mapping[
        TacticalAttachmentIdentity,
        TacticalCadenceAttachmentState,
    ]
    phase_assignments: Mapping[
        TacticalAttachmentIdentity,
        TacticalNativePhaseAssignment,
    ]
    committed_ordinal: int
    complete_from_tick_zero: bool


def _identity_from_state(value: object, *, label: str) -> TacticalAttachmentIdentity:
    keys = {
        "reporting_side",
        "observer_unit_id",
        "source_equipment_index",
        "sensor_id",
        "modeled_role",
    }
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{label} has invalid key topology")
    return TacticalAttachmentIdentity(
        reporting_side=value["reporting_side"],
        observer_unit_id=value["observer_unit_id"],
        source_equipment_index=value["source_equipment_index"],
        sensor_id=value["sensor_id"],
        modeled_role=value["modeled_role"],
    )


def _phase_assignment_from_state(
    value: object,
    *,
    label: str,
) -> TacticalNativePhaseAssignment:
    keys = {
        "identity",
        "native_period",
        "native_assignment_ordinal",
        "native_phase_residue",
    }
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{label} has invalid key topology")
    return TacticalNativePhaseAssignment(
        identity=_identity_from_state(value["identity"], label=f"{label} identity"),
        native_period=value["native_period"],
        native_assignment_ordinal=value["native_assignment_ordinal"],
        native_phase_residue=value["native_phase_residue"],
    )


def _attachment_state_from_state(
    value: object,
    *,
    label: str,
) -> TacticalCadenceAttachmentState:
    keys = {
        "identity",
        "native_period",
        "native_assignment_ordinal",
        "native_phase_residue",
        "last_admission_ordinal",
        "native_next_due",
        "native_pending_ready",
        "lod_next_due",
        "lod_pending_ready",
        "current_lod_period",
        "native_deferrals",
        "lod_deferrals",
        "native_recovery_admissions",
        "lod_recovery_admissions",
        "native_pending_deferral_ordinal",
        "lod_pending_deferral_ordinal",
        "native_last_recovered_deferral_ordinal",
        "native_last_recovery_ordinal",
        "lod_last_recovered_deferral_ordinal",
        "lod_last_recovery_ordinal",
        "lod_pending_deferral_period",
        "lod_last_recovered_deferral_period",
    }
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{label} has invalid key topology")
    last_admission = value["last_admission_ordinal"]
    if last_admission is not None:
        last_admission = _require_u64(
            last_admission,
            label=f"{label} last_admission_ordinal",
        )
    optional_ordinals: dict[str, int | None] = {}
    for name in (
        "native_pending_deferral_ordinal",
        "lod_pending_deferral_ordinal",
        "native_last_recovered_deferral_ordinal",
        "native_last_recovery_ordinal",
        "lod_last_recovered_deferral_ordinal",
        "lod_last_recovery_ordinal",
    ):
        parsed = value[name]
        if parsed is not None:
            parsed = _require_u64(parsed, label=f"{label} {name}")
        optional_ordinals[name] = parsed
    optional_periods: dict[str, int | None] = {}
    for name in (
        "lod_pending_deferral_period",
        "lod_last_recovered_deferral_period",
    ):
        parsed = value[name]
        if parsed is not None:
            parsed = _require_positive_period(parsed, label=f"{label} {name}")
        optional_periods[name] = parsed
    return TacticalCadenceAttachmentState(
        identity=_identity_from_state(
            value["identity"],
            label=f"{label} identity",
        ),
        native_period=value["native_period"],
        native_assignment_ordinal=value["native_assignment_ordinal"],
        native_phase_residue=value["native_phase_residue"],
        last_admission_ordinal=last_admission,
        native_next_due=value["native_next_due"],
        native_pending_ready=value["native_pending_ready"],
        lod_next_due=value["lod_next_due"],
        lod_pending_ready=value["lod_pending_ready"],
        current_lod_period=value["current_lod_period"],
        native_deferrals=value["native_deferrals"],
        lod_deferrals=value["lod_deferrals"],
        native_recovery_admissions=value["native_recovery_admissions"],
        lod_recovery_admissions=value["lod_recovery_admissions"],
        **optional_ordinals,
        **optional_periods,
    )


def _disposition_for(
    *,
    operational: bool,
    native_ready: bool,
    lod_ready: bool,
) -> TacticalCadenceDisposition:
    if not operational:
        return TacticalCadenceDisposition.OFFLINE
    if native_ready and lod_ready:
        return TacticalCadenceDisposition.ADMITTED
    if not native_ready and not lod_ready:
        return TacticalCadenceDisposition.DEFERRED_BOTH
    if not native_ready:
        return TacticalCadenceDisposition.DEFERRED_NATIVE
    return TacticalCadenceDisposition.DEFERRED_LOD


def _stage_recovery_evidence(
    state: TacticalCadenceAttachmentState,
    *,
    disposition: TacticalCadenceDisposition,
    ordinal: int,
) -> tuple[
    TacticalCadenceAttachmentState,
    tuple[TacticalCadenceRecovery, ...],
]:
    """Stage per-identity deferral/recovery evidence for one disposition."""
    changed = False
    recoveries: list[TacticalCadenceRecovery] = []
    last_admission_ordinal = state.last_admission_ordinal
    native_pending_ready = state.native_pending_ready
    lod_pending_ready = state.lod_pending_ready
    native_deferrals = state.native_deferrals
    lod_deferrals = state.lod_deferrals
    native_recovery_admissions = state.native_recovery_admissions
    lod_recovery_admissions = state.lod_recovery_admissions
    native_pending_deferral_ordinal = state.native_pending_deferral_ordinal
    lod_pending_deferral_ordinal = state.lod_pending_deferral_ordinal
    native_last_recovered_deferral_ordinal = state.native_last_recovered_deferral_ordinal
    native_last_recovery_ordinal = state.native_last_recovery_ordinal
    lod_last_recovered_deferral_ordinal = state.lod_last_recovered_deferral_ordinal
    lod_last_recovery_ordinal = state.lod_last_recovery_ordinal
    lod_pending_deferral_period = state.lod_pending_deferral_period
    lod_last_recovered_deferral_period = state.lod_last_recovered_deferral_period

    if (
        disposition is TacticalCadenceDisposition.DEFERRED_NATIVE
        or disposition is TacticalCadenceDisposition.DEFERRED_BOTH
    ):
        changed = True
        native_deferrals = _checked_add(
            native_deferrals,
            1,
            label="native cadence deferrals",
        )
        if native_pending_deferral_ordinal is None:
            native_pending_deferral_ordinal = ordinal
    if (
        disposition is TacticalCadenceDisposition.DEFERRED_LOD
        or disposition is TacticalCadenceDisposition.DEFERRED_BOTH
    ):
        changed = True
        lod_deferrals = _checked_add(
            lod_deferrals,
            1,
            label="LOD cadence deferrals",
        )
        if lod_pending_deferral_ordinal is None:
            lod_pending_deferral_ordinal = ordinal
            lod_pending_deferral_period = state.current_lod_period
    if disposition is TacticalCadenceDisposition.ADMITTED:
        changed = True
        last_admission_ordinal = ordinal
        native_pending_ready = False
        lod_pending_ready = False
        if native_pending_deferral_ordinal is not None:
            recoveries.append(
                TacticalCadenceRecovery(
                    axis=TacticalCadenceRecoveryAxis.NATIVE,
                    deferral_ordinal=native_pending_deferral_ordinal,
                    admission_ordinal=ordinal,
                    deferral_period=state.native_period,
                ),
            )
            native_recovery_admissions = _checked_add(
                native_recovery_admissions,
                1,
                label="native cadence recovery admissions",
            )
            native_last_recovered_deferral_ordinal = native_pending_deferral_ordinal
            native_last_recovery_ordinal = ordinal
            native_pending_deferral_ordinal = None
        if lod_pending_deferral_ordinal is not None:
            if lod_pending_deferral_period is None:  # pragma: no cover
                raise RuntimeError("LOD pending recovery lacks its origin period")
            recoveries.append(
                TacticalCadenceRecovery(
                    axis=TacticalCadenceRecoveryAxis.LOD,
                    deferral_ordinal=lod_pending_deferral_ordinal,
                    admission_ordinal=ordinal,
                    deferral_period=lod_pending_deferral_period,
                ),
            )
            lod_recovery_admissions = _checked_add(
                lod_recovery_admissions,
                1,
                label="LOD cadence recovery admissions",
            )
            lod_last_recovered_deferral_ordinal = lod_pending_deferral_ordinal
            lod_last_recovery_ordinal = ordinal
            lod_last_recovered_deferral_period = lod_pending_deferral_period
            lod_pending_deferral_ordinal = None
            lod_pending_deferral_period = None
    if not changed:
        return state, ()
    staged = TacticalCadenceAttachmentState(
        identity=state.identity,
        native_period=state.native_period,
        native_assignment_ordinal=state.native_assignment_ordinal,
        native_phase_residue=state.native_phase_residue,
        last_admission_ordinal=last_admission_ordinal,
        native_next_due=state.native_next_due,
        native_pending_ready=native_pending_ready,
        lod_next_due=state.lod_next_due,
        lod_pending_ready=lod_pending_ready,
        current_lod_period=state.current_lod_period,
        native_deferrals=native_deferrals,
        lod_deferrals=lod_deferrals,
        native_recovery_admissions=native_recovery_admissions,
        lod_recovery_admissions=lod_recovery_admissions,
        native_pending_deferral_ordinal=native_pending_deferral_ordinal,
        lod_pending_deferral_ordinal=lod_pending_deferral_ordinal,
        native_last_recovered_deferral_ordinal=native_last_recovered_deferral_ordinal,
        native_last_recovery_ordinal=native_last_recovery_ordinal,
        lod_last_recovered_deferral_ordinal=lod_last_recovered_deferral_ordinal,
        lod_last_recovery_ordinal=lod_last_recovery_ordinal,
        lod_pending_deferral_period=lod_pending_deferral_period,
        lod_last_recovered_deferral_period=lod_last_recovered_deferral_period,
    )
    return staged, tuple(recoveries)


def _advance_deadline(*, deadline: int, period: int, ordinal: int, label: str) -> int:
    if ordinal < deadline:
        return deadline
    step_count = ((ordinal - deadline) // period) + 1
    advance = step_count * period
    return _checked_add(deadline, advance, label=label)


def _next_phase_deadline(
    *,
    ordinal: int,
    period: int,
    residue: int,
    label: str,
) -> int:
    """Return the least representable deadline after ordinal in one residue."""
    remainder = ordinal % period
    delta = (residue - remainder) % period
    if delta == 0:
        delta = period
    return _checked_add(ordinal, delta, label=label)


def _apply_lod_period_change(
    state: TacticalCadenceAttachmentState,
    *,
    new_period: int,
    ordinal: int,
) -> TacticalCadenceAttachmentState:
    old_period = state.current_lod_period
    if new_period == old_period:
        return state
    last_admission = ordinal if state.last_admission_ordinal is None else state.last_admission_ordinal
    admission_deadline = _checked_add(
        last_admission,
        new_period,
        label="LOD period-change admission deadline",
    )
    if new_period < old_period:
        next_interval = _checked_add(
            ordinal,
            1,
            label="LOD promotion interval",
        )
        next_due = min(
            state.lod_next_due,
            max(next_interval, admission_deadline),
        )
    else:
        next_due = max(state.lod_next_due, admission_deadline)
    return TacticalCadenceAttachmentState(
        identity=state.identity,
        native_period=state.native_period,
        native_assignment_ordinal=state.native_assignment_ordinal,
        native_phase_residue=state.native_phase_residue,
        last_admission_ordinal=state.last_admission_ordinal,
        native_next_due=state.native_next_due,
        native_pending_ready=state.native_pending_ready,
        lod_next_due=next_due,
        lod_pending_ready=state.lod_pending_ready,
        current_lod_period=new_period,
        native_deferrals=state.native_deferrals,
        lod_deferrals=state.lod_deferrals,
        native_recovery_admissions=state.native_recovery_admissions,
        lod_recovery_admissions=state.lod_recovery_admissions,
        native_pending_deferral_ordinal=state.native_pending_deferral_ordinal,
        lod_pending_deferral_ordinal=state.lod_pending_deferral_ordinal,
        native_last_recovered_deferral_ordinal=state.native_last_recovered_deferral_ordinal,
        native_last_recovery_ordinal=state.native_last_recovery_ordinal,
        lod_last_recovered_deferral_ordinal=state.lod_last_recovered_deferral_ordinal,
        lod_last_recovery_ordinal=state.lod_last_recovery_ordinal,
        lod_pending_deferral_period=state.lod_pending_deferral_period,
        lod_last_recovered_deferral_period=state.lod_last_recovered_deferral_period,
    )


def _decision_to_state(decision: TacticalCadenceDecision) -> dict[str, Any]:
    return {
        "identity": decision.identity.get_state(),
        "native_period": decision.native_period,
        "native_assignment_ordinal": decision.native_assignment_ordinal,
        "native_phase_residue": decision.native_phase_residue,
        "lod_period": decision.lod_period,
        "native_ready": decision.native_ready,
        "lod_ready": decision.lod_ready,
        "operational": decision.operational,
        "admitted": decision.admitted,
        "first_cycle": decision.first_cycle,
        "disposition": decision.disposition.value,
        "recoveries": [recovery.get_state() for recovery in decision.recoveries],
    }


def _observer_to_state(observer: TacticalObserverIdentity) -> dict[str, str]:
    return {
        "reporting_side": observer.reporting_side,
        "observer_unit_id": observer.observer_unit_id,
    }


def _canonical_sha256(value: dict[str, Any]) -> str:
    raw = json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _phase_assignment_order_key(
    assignment: TacticalNativePhaseAssignment,
) -> tuple[tuple[str, str, str, int], int, tuple[str, str, int, str, str]]:
    identity = assignment.identity
    return (
        (
            identity.reporting_side,
            identity.sensor_id,
            identity.modeled_role,
            assignment.native_period,
        ),
        assignment.native_assignment_ordinal,
        (
            identity.reporting_side,
            identity.observer_unit_id,
            identity.source_equipment_index,
            identity.sensor_id,
            identity.modeled_role,
        ),
    )


def _canonical_phase_assignments(
    assignments: Iterable[TacticalNativePhaseAssignment],
) -> tuple[TacticalNativePhaseAssignment, ...]:
    return tuple(sorted(assignments, key=_phase_assignment_order_key))


def _phase_assignments_sha256(
    assignments: Iterable[TacticalNativePhaseAssignment],
) -> str:
    canonical = _canonical_phase_assignments(assignments)
    return _canonical_sha256(
        {
            "native_phase_assignments": [assignment.get_state() for assignment in canonical],
        },
    )


def _validate_phase_assignment_registry(
    assignments: tuple[TacticalNativePhaseAssignment, ...],
) -> None:
    identities = tuple(assignment.identity for assignment in assignments)
    if len(set(identities)) != len(identities):
        raise ValueError("native phase registry contains duplicate identities")
    if assignments != _canonical_phase_assignments(assignments):
        raise ValueError("native phase registry is not in canonical order")

    ordinals_by_group: dict[_NativePhaseGroupKey, list[int]] = {}
    for assignment in assignments:
        ordinals_by_group.setdefault(assignment.group, []).append(
            assignment.native_assignment_ordinal,
        )
    for ordinals in ordinals_by_group.values():
        if ordinals != list(range(len(ordinals))):
            raise ValueError(
                "native phase registry group ordinals must be contiguous from zero",
            )


_DISPOSITION_CODES: dict[TacticalCadenceDisposition, int] = {
    member: index for index, member in enumerate(TacticalCadenceDisposition)
}
_PACK_DECISION = struct.Struct("<4Q6B").pack
_PACK_STATE_SIMPLE = struct.Struct("<4Q?Q?Q?5Q").pack
_PACK_STATE_FULL = struct.Struct("<4Q?Q?Q?5Q8B8Q").pack
_PACK_ASSIGNMENT = struct.Struct("<3Q").pack
_PACK_DS_SIMPLE = struct.Struct("<4Q6B4Q?Q?Q?5Q").pack
_PACK_DS_FULL = struct.Struct("<4Q6B4Q?Q?Q?5Q8B8Q").pack
_PACK_U32 = struct.Struct("<I").pack
_PACK_U64 = struct.Struct("<Q").pack

_ATT_SET_SIDE = TacticalAttachmentIdentity.reporting_side.__set__
_ATT_SET_OBS = TacticalAttachmentIdentity.observer_unit_id.__set__
_ATT_SET_IDX = TacticalAttachmentIdentity.source_equipment_index.__set__
_ATT_SET_SEN = TacticalAttachmentIdentity.sensor_id.__set__
_ATT_SET_ROLE = TacticalAttachmentIdentity.modeled_role.__set__

_ST_SET_IDENT = TacticalCadenceAttachmentState.identity.__set__
_ST_SET_NP = TacticalCadenceAttachmentState.native_period.__set__
_ST_SET_NA = TacticalCadenceAttachmentState.native_assignment_ordinal.__set__
_ST_SET_NR = TacticalCadenceAttachmentState.native_phase_residue.__set__
_ST_SET_LA = TacticalCadenceAttachmentState.last_admission_ordinal.__set__
_ST_SET_NDUE = TacticalCadenceAttachmentState.native_next_due.__set__
_ST_SET_NPRE = TacticalCadenceAttachmentState.native_pending_ready.__set__
_ST_SET_LDUE = TacticalCadenceAttachmentState.lod_next_due.__set__
_ST_SET_LPRE = TacticalCadenceAttachmentState.lod_pending_ready.__set__
_ST_SET_CLP = TacticalCadenceAttachmentState.current_lod_period.__set__
_ST_SET_NDEF = TacticalCadenceAttachmentState.native_deferrals.__set__
_ST_SET_LDEF = TacticalCadenceAttachmentState.lod_deferrals.__set__
_ST_SET_NREC = TacticalCadenceAttachmentState.native_recovery_admissions.__set__
_ST_SET_LREC = TacticalCadenceAttachmentState.lod_recovery_admissions.__set__
_ST_SET_NPEND = TacticalCadenceAttachmentState.native_pending_deferral_ordinal.__set__
_ST_SET_LPEND = TacticalCadenceAttachmentState.lod_pending_deferral_ordinal.__set__
_ST_SET_NLDEF = TacticalCadenceAttachmentState.native_last_recovered_deferral_ordinal.__set__
_ST_SET_NLREC = TacticalCadenceAttachmentState.native_last_recovery_ordinal.__set__
_ST_SET_LLDEF = TacticalCadenceAttachmentState.lod_last_recovered_deferral_ordinal.__set__
_ST_SET_LLREC = TacticalCadenceAttachmentState.lod_last_recovery_ordinal.__set__
_ST_SET_LPPER = TacticalCadenceAttachmentState.lod_pending_deferral_period.__set__
_ST_SET_LLPER = TacticalCadenceAttachmentState.lod_last_recovered_deferral_period.__set__

_AS_SET_IDENT = TacticalNativePhaseAssignment.identity.__set__
_AS_SET_NP = TacticalNativePhaseAssignment.native_period.__set__
_AS_SET_NA = TacticalNativePhaseAssignment.native_assignment_ordinal.__set__
_AS_SET_NR = TacticalNativePhaseAssignment.native_phase_residue.__set__

_DEC_SET_IDENT = TacticalCadenceDecision.identity.__set__
_DEC_SET_NP = TacticalCadenceDecision.native_period.__set__
_DEC_SET_NA = TacticalCadenceDecision.native_assignment_ordinal.__set__
_DEC_SET_NR = TacticalCadenceDecision.native_phase_residue.__set__
_DEC_SET_LP = TacticalCadenceDecision.lod_period.__set__
_DEC_SET_NREADY = TacticalCadenceDecision.native_ready.__set__
_DEC_SET_LREADY = TacticalCadenceDecision.lod_ready.__set__
_DEC_SET_OP = TacticalCadenceDecision.operational.__set__
_DEC_SET_ADM = TacticalCadenceDecision.admitted.__set__
_DEC_SET_FC = TacticalCadenceDecision.first_cycle.__set__
_DEC_SET_DISP = TacticalCadenceDecision.disposition.__set__
_DEC_SET_REC = TacticalCadenceDecision.recoveries.__set__

_PLAN_SET_ORD = TacticalCadencePlan.ordinal.__set__
_PLAN_SET_DEC = TacticalCadencePlan.decisions.__set__
_PLAN_SET_WIT = TacticalCadencePlan.witness_promoted_observers.__set__
_PLAN_SET_ST = TacticalCadencePlan._staged_states.__set__
_PLAN_SET_PA = TacticalCadencePlan._staged_phase_assignments.__set__
_PLAN_SET_OWN = TacticalCadencePlan._owner_token.__set__
_PLAN_SET_DBI = TacticalCadencePlan._decisions_by_identity.__set__
_PLAN_SET_SBI = TacticalCadencePlan._states_by_identity.__set__


def _interval_plan_fingerprint(plan: TacticalCadencePlan) -> str:
    ordinal = plan.ordinal
    t = type
    int_ = int
    str_ = str
    bool_ = bool
    if t(ordinal) is not int_:
        return _canonical_sha256(
            {
                "ordinal": ordinal,
                "decisions": [_decision_to_state(decision) for decision in plan.decisions],
                "witness_promoted_observers": [
                    _observer_to_state(observer) for observer in plan.witness_promoted_observers
                ],
                "staged_states": [state.get_state() for state in plan.staged_states],
                "staged_phase_assignments": [assignment.get_state() for assignment in plan.phase_assignments],
            }
        )

    att_cls = TacticalAttachmentIdentity
    dec_cls = TacticalCadenceDecision
    disp_cls = TacticalCadenceDisposition
    state_cls = TacticalCadenceAttachmentState
    assign_cls = TacticalNativePhaseAssignment
    obs_cls = TacticalObserverIdentity
    disp_codes = _DISPOSITION_CODES
    struct_err = struct.error

    decisions = plan.decisions
    staged_states = plan.staged_states
    phase_assignments = plan.phase_assignments
    witness_promoted = plan.witness_promoted_observers
    pack_assign = _PACK_ASSIGNMENT
    if len(decisions) == len(staged_states):
        pack_ds_simple = _PACK_DS_SIMPLE
        pack_ds_full = _PACK_DS_FULL
        pack_u32 = _PACK_U32
        pack_u64 = _PACK_U64
        u64_max = _U64_MAX
        z_parts: list[bytes] = [f"Z2:{ordinal}|".encode("ascii")]
        z_append = z_parts.append
        ssr_cache: dict[tuple[str, str, str], bytes] = {}
        ssr_get = ssr_cache.get
        z_ident_cache: dict[int, tuple[TacticalAttachmentIdentity, bytes]] = {}
        z_ident_get = z_ident_cache.get
        zip_ok = True
        try:
            for d, s in zip(decisions, staged_states):
                if t(d) is not dec_cls or t(s) is not state_cls:
                    zip_ok = False
                    break
                ident = d.identity
                if s.identity is not ident or t(ident) is not att_cls or d.recoveries:
                    zip_ok = False
                    break
                i_side = ident.reporting_side
                i_obs = ident.observer_unit_id
                i_idx = ident.source_equipment_index
                i_sen = ident.sensor_id
                i_role = ident.modeled_role
                disp = d.disposition
                d_np = d.native_period
                d_na = d.native_assignment_ordinal
                d_nr = d.native_phase_residue
                d_lp = d.lod_period
                d_nready = d.native_ready
                d_lready = d.lod_ready
                d_op = d.operational
                d_adm = d.admitted
                d_fc = d.first_cycle
                s_np = s.native_period
                s_na = s.native_assignment_ordinal
                s_nr = s.native_phase_residue
                last_adm = s.last_admission_ordinal
                s_ndue = s.native_next_due
                s_npre = s.native_pending_ready
                s_ldue = s.lod_next_due
                s_lpre = s.lod_pending_ready
                s_clp = s.current_lod_period
                s_ndef = s.native_deferrals
                s_ldef = s.lod_deferrals
                s_nrec = s.native_recovery_admissions
                s_lrec = s.lod_recovery_admissions
                if not (
                    t(i_side) is str_
                    and t(i_obs) is str_
                    and t(i_idx) is int_
                    and 0 <= i_idx <= u64_max
                    and t(i_sen) is str_
                    and t(i_role) is str_
                    and t(disp) is disp_cls
                    and t(d_np) is int_
                    and t(d_na) is int_
                    and t(d_nr) is int_
                    and t(d_lp) is int_
                    and t(d_nready) is bool_
                    and t(d_lready) is bool_
                    and t(d_op) is bool_
                    and t(d_adm) is bool_
                    and t(d_fc) is bool_
                    and t(s_np) is int_
                    and t(s_na) is int_
                    and t(s_nr) is int_
                    and (last_adm is None or t(last_adm) is int_)
                    and t(s_ndue) is int_
                    and t(s_npre) is bool_
                    and t(s_ldue) is int_
                    and t(s_lpre) is bool_
                    and t(s_clp) is int_
                    and t(s_ndef) is int_
                    and t(s_ldef) is int_
                    and t(s_nrec) is int_
                    and t(s_lrec) is int_
                ):
                    zip_ok = False
                    break
                ssr_key = (i_side, i_sen, i_role)
                ssr_b = ssr_get(ssr_key)
                if ssr_b is None:
                    b_side = i_side.encode("utf-8")
                    b_sen = i_sen.encode("utf-8")
                    b_role = i_role.encode("utf-8")
                    ssr_b = (
                        pack_u32(len(b_side))
                        + b_side
                        + pack_u32(len(b_sen))
                        + b_sen
                        + pack_u32(len(b_role))
                        + b_role
                    )
                    ssr_cache[ssr_key] = ssr_b
                b_obs = i_obs.encode("utf-8")
                ident_b = ssr_b + pack_u32(len(b_obs)) + b_obs + pack_u64(i_idx)
                z_ident_cache[id(ident)] = (ident, ident_b)
                n_pend_def = s.native_pending_deferral_ordinal
                l_pend_def = s.lod_pending_deferral_ordinal
                n_last_def = s.native_last_recovered_deferral_ordinal
                n_last_rec = s.native_last_recovery_ordinal
                l_last_def = s.lod_last_recovered_deferral_ordinal
                l_last_rec = s.lod_last_recovery_ordinal
                l_pend_per = s.lod_pending_deferral_period
                l_last_per = s.lod_last_recovered_deferral_period
                if (
                    n_pend_def is None
                    and l_pend_def is None
                    and n_last_def is None
                    and n_last_rec is None
                    and l_last_def is None
                    and l_last_rec is None
                    and l_pend_per is None
                    and l_last_per is None
                ):
                    packed = pack_ds_simple(
                        d_np,
                        d_na,
                        d_nr,
                        d_lp,
                        d_nready,
                        d_lready,
                        d_op,
                        d_adm,
                        d_fc,
                        disp_codes[disp],
                        s_np,
                        s_na,
                        s_nr,
                        0 if last_adm is None else last_adm,
                        last_adm is not None,
                        s_ndue,
                        s_npre,
                        s_ldue,
                        s_lpre,
                        s_clp,
                        s_ndef,
                        s_ldef,
                        s_nrec,
                        s_lrec,
                    )
                    z_append(b"D" + ident_b + packed)
                elif (
                    (n_pend_def is None or t(n_pend_def) is int_)
                    and (l_pend_def is None or t(l_pend_def) is int_)
                    and (n_last_def is None or t(n_last_def) is int_)
                    and (n_last_rec is None or t(n_last_rec) is int_)
                    and (l_last_def is None or t(l_last_def) is int_)
                    and (l_last_rec is None or t(l_last_rec) is int_)
                    and (l_pend_per is None or t(l_pend_per) is int_)
                    and (l_last_per is None or t(l_last_per) is int_)
                ):
                    packed = pack_ds_full(
                        d_np,
                        d_na,
                        d_nr,
                        d_lp,
                        d_nready,
                        d_lready,
                        d_op,
                        d_adm,
                        d_fc,
                        disp_codes[disp],
                        s_np,
                        s_na,
                        s_nr,
                        0 if last_adm is None else last_adm,
                        last_adm is not None,
                        s_ndue,
                        s_npre,
                        s_ldue,
                        s_lpre,
                        s_clp,
                        s_ndef,
                        s_ldef,
                        s_nrec,
                        s_lrec,
                        n_pend_def is not None,
                        l_pend_def is not None,
                        n_last_def is not None,
                        n_last_rec is not None,
                        l_last_def is not None,
                        l_last_rec is not None,
                        l_pend_per is not None,
                        l_last_per is not None,
                        0 if n_pend_def is None else n_pend_def,
                        0 if l_pend_def is None else l_pend_def,
                        0 if n_last_def is None else n_last_def,
                        0 if n_last_rec is None else n_last_rec,
                        0 if l_last_def is None else l_last_def,
                        0 if l_last_rec is None else l_last_rec,
                        0 if l_pend_per is None else l_pend_per,
                        0 if l_last_per is None else l_last_per,
                    )
                    z_append(b"E" + ident_b + packed)
                else:
                    zip_ok = False
                    break
            if zip_ok and witness_promoted:
                z_append(b"|W:")
                for observer in witness_promoted:
                    if t(observer) is not obs_cls:
                        zip_ok = False
                        break
                    o_side = observer.reporting_side
                    o_uid = observer.observer_unit_id
                    if t(o_side) is not str_ or t(o_uid) is not str_:
                        zip_ok = False
                        break
                    b_os = o_side.encode("utf-8")
                    b_ou = o_uid.encode("utf-8")
                    z_append(pack_u32(len(b_os)) + b_os + pack_u32(len(b_ou)) + b_ou)
            if zip_ok:
                z_append(b"|P:")
                for assignment in phase_assignments:
                    if t(assignment) is not assign_cls:
                        zip_ok = False
                        break
                    a_ident = assignment.identity
                    cached = z_ident_get(id(a_ident))
                    if cached is not None and cached[0] is a_ident:
                        a_ident_b = cached[1]
                    elif t(a_ident) is att_cls:
                        ai_side = a_ident.reporting_side
                        ai_obs = a_ident.observer_unit_id
                        ai_idx = a_ident.source_equipment_index
                        ai_sen = a_ident.sensor_id
                        ai_role = a_ident.modeled_role
                        if not (
                            t(ai_side) is str_
                            and t(ai_obs) is str_
                            and t(ai_idx) is int_
                            and 0 <= ai_idx <= u64_max
                            and t(ai_sen) is str_
                            and t(ai_role) is str_
                        ):
                            zip_ok = False
                            break
                        ssr_key = (ai_side, ai_sen, ai_role)
                        ssr_b = ssr_get(ssr_key)
                        if ssr_b is None:
                            b_side = ai_side.encode("utf-8")
                            b_sen = ai_sen.encode("utf-8")
                            b_role = ai_role.encode("utf-8")
                            ssr_b = (
                                pack_u32(len(b_side))
                                + b_side
                                + pack_u32(len(b_sen))
                                + b_sen
                                + pack_u32(len(b_role))
                                + b_role
                            )
                            ssr_cache[ssr_key] = ssr_b
                        b_obs = ai_obs.encode("utf-8")
                        a_ident_b = ssr_b + pack_u32(len(b_obs)) + b_obs + pack_u64(ai_idx)
                        z_ident_cache[id(a_ident)] = (a_ident, a_ident_b)
                    else:
                        zip_ok = False
                        break
                    a_np = assignment.native_period
                    a_na = assignment.native_assignment_ordinal
                    a_nr = assignment.native_phase_residue
                    if not (t(a_np) is int_ and t(a_na) is int_ and t(a_nr) is int_):
                        zip_ok = False
                        break
                    z_append(b"P" + a_ident_b + pack_assign(a_np, a_na, a_nr))
        except (struct_err, UnicodeEncodeError):
            zip_ok = False
        if zip_ok:
            return hashlib.sha256(b"".join(z_parts)).hexdigest()

    pack_dec = _PACK_DECISION
    pack_st_simple = _PACK_STATE_SIMPLE
    pack_st_full = _PACK_STATE_FULL
    ident_cache: dict[int, tuple[TacticalAttachmentIdentity, bytes]] = {}
    ident_get = ident_cache.get

    parts: list[bytes] = [f"o:{ordinal}|d:".encode("ascii")]
    append = parts.append
    for decision in decisions:
        if t(decision) is dec_cls:
            ident = decision.identity
            ident_id = id(ident)
            cached_ident = ident_get(ident_id)
            if cached_ident is not None and cached_ident[0] is ident:
                ident_b = cached_ident[1]
            elif t(ident) is att_cls:
                i_side = ident.reporting_side
                i_obs = ident.observer_unit_id
                i_idx = ident.source_equipment_index
                i_sen = ident.sensor_id
                i_role = ident.modeled_role
                if (
                    t(i_side) is str_
                    and t(i_obs) is str_
                    and t(i_idx) is int_
                    and t(i_sen) is str_
                    and t(i_role) is str_
                ):
                    ident_b = f"{i_side!r},{i_obs!r},{i_idx},{i_sen!r},{i_role!r}\x00".encode("utf-8")
                    ident_cache[ident_id] = (ident, ident_b)
                else:
                    ident_b = b""
            else:
                ident_b = b""
            disp = decision.disposition
            d_np = decision.native_period
            d_na = decision.native_assignment_ordinal
            d_nr = decision.native_phase_residue
            d_lp = decision.lod_period
            d_nready = decision.native_ready
            d_lready = decision.lod_ready
            d_op = decision.operational
            d_adm = decision.admitted
            d_fc = decision.first_cycle
            if (
                ident_b
                and t(d_np) is int_
                and t(d_na) is int_
                and t(d_nr) is int_
                and t(d_lp) is int_
                and t(d_nready) is bool_
                and t(d_lready) is bool_
                and t(d_op) is bool_
                and t(d_adm) is bool_
                and t(d_fc) is bool_
                and t(disp) is disp_cls
                and not decision.recoveries
            ):
                try:
                    packed = pack_dec(
                        d_np,
                        d_na,
                        d_nr,
                        d_lp,
                        d_nready,
                        d_lready,
                        d_op,
                        d_adm,
                        d_fc,
                        disp_codes[disp],
                    )
                    append(b"D")
                    append(ident_b)
                    append(packed)
                    continue
                except struct_err:
                    pass
        append(b"F:")
        append(
            json.dumps(
                _decision_to_state(decision),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        append(b";")

    append(b"|w:")
    for observer in plan.witness_promoted_observers:
        if t(observer) is obs_cls:
            o_side = observer.reporting_side
            o_uid = observer.observer_unit_id
            if t(o_side) is str_ and t(o_uid) is str_:
                append(f"({o_side!r},{o_uid!r});".encode("utf-8"))
                continue
        append(b"F:")
        append(
            json.dumps(
                _observer_to_state(observer),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        append(b";")

    append(b"|s:")
    for state in plan.staged_states:
        if t(state) is state_cls:
            ident = state.identity
            ident_id = id(ident)
            cached_ident = ident_get(ident_id)
            if cached_ident is not None and cached_ident[0] is ident:
                ident_b = cached_ident[1]
            elif t(ident) is att_cls:
                i_side = ident.reporting_side
                i_obs = ident.observer_unit_id
                i_idx = ident.source_equipment_index
                i_sen = ident.sensor_id
                i_role = ident.modeled_role
                if (
                    t(i_side) is str_
                    and t(i_obs) is str_
                    and t(i_idx) is int_
                    and t(i_sen) is str_
                    and t(i_role) is str_
                ):
                    ident_b = f"{i_side!r},{i_obs!r},{i_idx},{i_sen!r},{i_role!r}\x00".encode("utf-8")
                    ident_cache[ident_id] = (ident, ident_b)
                else:
                    ident_b = b""
            else:
                ident_b = b""
            s_np = state.native_period
            s_na = state.native_assignment_ordinal
            s_nr = state.native_phase_residue
            last_adm = state.last_admission_ordinal
            s_ndue = state.native_next_due
            s_npre = state.native_pending_ready
            s_ldue = state.lod_next_due
            s_lpre = state.lod_pending_ready
            s_clp = state.current_lod_period
            s_ndef = state.native_deferrals
            s_ldef = state.lod_deferrals
            s_nrec = state.native_recovery_admissions
            s_lrec = state.lod_recovery_admissions
            n_pend_def = state.native_pending_deferral_ordinal
            l_pend_def = state.lod_pending_deferral_ordinal
            n_last_def = state.native_last_recovered_deferral_ordinal
            n_last_rec = state.native_last_recovery_ordinal
            l_last_def = state.lod_last_recovered_deferral_ordinal
            l_last_rec = state.lod_last_recovery_ordinal
            l_pend_per = state.lod_pending_deferral_period
            l_last_per = state.lod_last_recovered_deferral_period
            if (
                ident_b
                and t(s_np) is int_
                and t(s_na) is int_
                and t(s_nr) is int_
                and (last_adm is None or t(last_adm) is int_)
                and t(s_ndue) is int_
                and t(s_npre) is bool_
                and t(s_ldue) is int_
                and t(s_lpre) is bool_
                and t(s_clp) is int_
                and t(s_ndef) is int_
                and t(s_ldef) is int_
                and t(s_nrec) is int_
                and t(s_lrec) is int_
            ):
                if (
                    n_pend_def is None
                    and l_pend_def is None
                    and n_last_def is None
                    and n_last_rec is None
                    and l_last_def is None
                    and l_last_rec is None
                    and l_pend_per is None
                    and l_last_per is None
                ):
                    try:
                        packed = pack_st_simple(
                            s_np,
                            s_na,
                            s_nr,
                            0 if last_adm is None else last_adm,
                            last_adm is not None,
                            s_ndue,
                            s_npre,
                            s_ldue,
                            s_lpre,
                            s_clp,
                            s_ndef,
                            s_ldef,
                            s_nrec,
                            s_lrec,
                        )
                        append(b"S")
                        append(ident_b)
                        append(packed)
                        continue
                    except struct_err:
                        pass
                elif (
                    (n_pend_def is None or t(n_pend_def) is int_)
                    and (l_pend_def is None or t(l_pend_def) is int_)
                    and (n_last_def is None or t(n_last_def) is int_)
                    and (n_last_rec is None or t(n_last_rec) is int_)
                    and (l_last_def is None or t(l_last_def) is int_)
                    and (l_last_rec is None or t(l_last_rec) is int_)
                    and (l_pend_per is None or t(l_pend_per) is int_)
                    and (l_last_per is None or t(l_last_per) is int_)
                ):
                    try:
                        packed = pack_st_full(
                            s_np,
                            s_na,
                            s_nr,
                            0 if last_adm is None else last_adm,
                            last_adm is not None,
                            s_ndue,
                            s_npre,
                            s_ldue,
                            s_lpre,
                            s_clp,
                            s_ndef,
                            s_ldef,
                            s_nrec,
                            s_lrec,
                            n_pend_def is not None,
                            l_pend_def is not None,
                            n_last_def is not None,
                            n_last_rec is not None,
                            l_last_def is not None,
                            l_last_rec is not None,
                            l_pend_per is not None,
                            l_last_per is not None,
                            0 if n_pend_def is None else n_pend_def,
                            0 if l_pend_def is None else l_pend_def,
                            0 if n_last_def is None else n_last_def,
                            0 if n_last_rec is None else n_last_rec,
                            0 if l_last_def is None else l_last_def,
                            0 if l_last_rec is None else l_last_rec,
                            0 if l_pend_per is None else l_pend_per,
                            0 if l_last_per is None else l_last_per,
                        )
                        append(b"E")
                        append(ident_b)
                        append(packed)
                        continue
                    except struct_err:
                        pass
        append(b"F:")
        append(
            json.dumps(
                state.get_state(),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        append(b";")

    append(b"|p:")
    for assignment in plan.phase_assignments:
        if t(assignment) is assign_cls:
            ident = assignment.identity
            ident_id = id(ident)
            cached_ident = ident_get(ident_id)
            if cached_ident is not None and cached_ident[0] is ident:
                ident_b = cached_ident[1]
            elif t(ident) is att_cls:
                i_side = ident.reporting_side
                i_obs = ident.observer_unit_id
                i_idx = ident.source_equipment_index
                i_sen = ident.sensor_id
                i_role = ident.modeled_role
                if (
                    t(i_side) is str_
                    and t(i_obs) is str_
                    and t(i_idx) is int_
                    and t(i_sen) is str_
                    and t(i_role) is str_
                ):
                    ident_b = f"{i_side!r},{i_obs!r},{i_idx},{i_sen!r},{i_role!r}\x00".encode("utf-8")
                    ident_cache[ident_id] = (ident, ident_b)
                else:
                    ident_b = b""
            else:
                ident_b = b""
            a_np = assignment.native_period
            a_na = assignment.native_assignment_ordinal
            a_nr = assignment.native_phase_residue
            if ident_b and t(a_np) is int_ and t(a_na) is int_ and t(a_nr) is int_:
                try:
                    packed = pack_assign(a_np, a_na, a_nr)
                    append(b"P")
                    append(ident_b)
                    append(packed)
                    continue
                except struct_err:
                    pass
        append(b"F:")
        append(
            json.dumps(
                assignment.get_state(),
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        append(b";")

    return hashlib.sha256(b"".join(parts)).hexdigest()


def _restore_plan_fingerprint(plan: TacticalCadenceRestorePlan) -> str:
    return _canonical_sha256(
        {
            "schema_version": plan.schema_version,
            "committed_ordinal": plan.committed_ordinal,
            "complete_from_tick_zero": plan.complete_from_tick_zero,
            "attachments": [state.get_state() for state in plan.attachment_states],
            "native_phase_assignments": [assignment.get_state() for assignment in plan.phase_assignments],
            "native_phase_assignments_sha256": plan.phase_assignments_sha256,
        }
    )


def _detached_attachment_identity(
    identity: TacticalAttachmentIdentity,
) -> TacticalAttachmentIdentity:
    """Copy one validated attachment identity into a private graph."""
    return TacticalAttachmentIdentity(
        reporting_side=identity.reporting_side,
        observer_unit_id=identity.observer_unit_id,
        source_equipment_index=identity.source_equipment_index,
        sensor_id=identity.sensor_id,
        modeled_role=identity.modeled_role,
    )


def _detached_cadence_state_graph(
    *,
    states: Iterable[TacticalCadenceAttachmentState],
    phase_assignments: Iterable[TacticalNativePhaseAssignment],
) -> tuple[
    dict[TacticalAttachmentIdentity, TacticalCadenceAttachmentState],
    dict[TacticalAttachmentIdentity, TacticalNativePhaseAssignment],
]:
    """Copy one cadence graph with one canonical identity per attachment."""
    t = type
    str_ = str
    int_ = int
    bool_ = bool
    new_obj = _NEW_OBJ
    state_cls = TacticalCadenceAttachmentState
    assign_cls = TacticalNativePhaseAssignment
    ident_cls = TacticalAttachmentIdentity
    att_s_side = _ATT_SET_SIDE
    att_s_obs = _ATT_SET_OBS
    att_s_idx = _ATT_SET_IDX
    att_s_sen = _ATT_SET_SEN
    att_s_role = _ATT_SET_ROLE
    st_s_ident = _ST_SET_IDENT
    st_s_np = _ST_SET_NP
    st_s_na = _ST_SET_NA
    st_s_nr = _ST_SET_NR
    st_s_la = _ST_SET_LA
    st_s_ndue = _ST_SET_NDUE
    st_s_npre = _ST_SET_NPRE
    st_s_ldue = _ST_SET_LDUE
    st_s_lpre = _ST_SET_LPRE
    st_s_clp = _ST_SET_CLP
    st_s_ndef = _ST_SET_NDEF
    st_s_ldef = _ST_SET_LDEF
    st_s_nrec = _ST_SET_NREC
    st_s_lrec = _ST_SET_LREC
    st_s_npend = _ST_SET_NPEND
    st_s_lpend = _ST_SET_LPEND
    st_s_nldef = _ST_SET_NLDEF
    st_s_nlrec = _ST_SET_NLREC
    st_s_lldef = _ST_SET_LLDEF
    st_s_llrec = _ST_SET_LLREC
    st_s_lpper = _ST_SET_LPPER
    st_s_llper = _ST_SET_LLPER
    as_s_ident = _AS_SET_IDENT
    as_s_np = _AS_SET_NP
    as_s_na = _AS_SET_NA
    as_s_nr = _AS_SET_NR
    u64_max = _U64_MAX
    v_ids = _VERIFIED_ASCII_IDS

    detached_identities: dict[
        tuple[str, str, int, str, str],
        TacticalAttachmentIdentity,
    ] = {}
    ident_get = detached_identities.get
    ident_by_src_id: dict[int, tuple[TacticalAttachmentIdentity, TacticalAttachmentIdentity]] = {}
    src_id_get = ident_by_src_id.get

    detached_states: dict[
        TacticalAttachmentIdentity,
        TacticalCadenceAttachmentState,
    ] = {}
    for state in states:
        ident = state.identity
        src_id = id(ident)
        cached_src = src_id_get(src_id)
        if cached_src is not None and cached_src[0] is ident:
            identity = cached_src[1]
        else:
            r_side = ident.reporting_side
            r_obs = ident.observer_unit_id
            r_idx = ident.source_equipment_index
            r_sen = ident.sensor_id
            r_role = ident.modeled_role
            key = (r_side, r_obs, r_idx, r_sen, r_role)
            identity = ident_get(key)
            if identity is None:
                if (
                    t(ident) is ident_cls
                    and t(r_side) is str_
                    and r_side in v_ids
                    and t(r_obs) is str_
                    and r_obs in v_ids
                    and t(r_idx) is int_
                    and 0 <= r_idx <= u64_max
                    and t(r_sen) is str_
                    and r_sen in v_ids
                    and t(r_role) is str_
                    and r_role in v_ids
                ):
                    identity = new_obj(ident_cls)
                    att_s_side(identity, r_side)
                    att_s_obs(identity, r_obs)
                    att_s_idx(identity, r_idx)
                    att_s_sen(identity, r_sen)
                    att_s_role(identity, r_role)
                else:
                    identity = ident_cls(
                        reporting_side=r_side,
                        observer_unit_id=r_obs,
                        source_equipment_index=r_idx,
                        sensor_id=r_sen,
                        modeled_role=r_role,
                    )
                detached_identities[key] = identity
            ident_by_src_id[src_id] = (ident, identity)
        if t(state) is state_cls:
            s_np = state.native_period
            s_na = state.native_assignment_ordinal
            s_nr = state.native_phase_residue
            s_la = state.last_admission_ordinal
            s_ndue = state.native_next_due
            s_npre = state.native_pending_ready
            s_ldue = state.lod_next_due
            s_lpre = state.lod_pending_ready
            s_clp = state.current_lod_period
            s_ndef = state.native_deferrals
            s_ldef = state.lod_deferrals
            s_nrec = state.native_recovery_admissions
            s_lrec = state.lod_recovery_admissions
            s_npend = state.native_pending_deferral_ordinal
            s_lpend = state.lod_pending_deferral_ordinal
            s_nldef = state.native_last_recovered_deferral_ordinal
            s_nlrec = state.native_last_recovery_ordinal
            s_lldef = state.lod_last_recovered_deferral_ordinal
            s_llrec = state.lod_last_recovery_ordinal
            s_lpper = state.lod_pending_deferral_period
            s_llper = state.lod_last_recovered_deferral_period
            if (
                t(s_np) is int_
                and 0 < s_np <= u64_max
                and t(s_na) is int_
                and 0 <= s_na <= u64_max
                and t(s_nr) is int_
                and s_nr == s_na % s_np
                and (s_la is None or (t(s_la) is int_ and 0 <= s_la <= u64_max))
                and t(s_ndue) is int_
                and 0 <= s_ndue <= u64_max
                and t(s_npre) is bool_
                and t(s_ldue) is int_
                and 0 <= s_ldue <= u64_max
                and t(s_lpre) is bool_
                and t(s_clp) is int_
                and 0 < s_clp <= u64_max
                and t(s_ndef) is int_
                and s_ndef == 0
                and t(s_ldef) is int_
                and s_ldef == 0
                and t(s_nrec) is int_
                and s_nrec == 0
                and t(s_lrec) is int_
                and s_lrec == 0
                and s_npend is None
                and s_lpend is None
                and s_nldef is None
                and s_nlrec is None
                and s_lldef is None
                and s_llrec is None
                and s_lpper is None
                and s_llper is None
            ):
                ds = new_obj(state_cls)
                st_s_ident(ds, identity)
                st_s_np(ds, s_np)
                st_s_na(ds, s_na)
                st_s_nr(ds, s_nr)
                st_s_la(ds, s_la)
                st_s_ndue(ds, s_ndue)
                st_s_npre(ds, s_npre)
                st_s_ldue(ds, s_ldue)
                st_s_lpre(ds, s_lpre)
                st_s_clp(ds, s_clp)
                st_s_ndef(ds, 0)
                st_s_ldef(ds, 0)
                st_s_nrec(ds, 0)
                st_s_lrec(ds, 0)
                st_s_npend(ds, None)
                st_s_lpend(ds, None)
                st_s_nldef(ds, None)
                st_s_nlrec(ds, None)
                st_s_lldef(ds, None)
                st_s_llrec(ds, None)
                st_s_lpper(ds, None)
                st_s_llper(ds, None)
                detached_states[identity] = ds
                continue
        detached_states[identity] = state_cls(
            identity=identity,
            native_period=state.native_period,
            native_assignment_ordinal=state.native_assignment_ordinal,
            native_phase_residue=state.native_phase_residue,
            last_admission_ordinal=state.last_admission_ordinal,
            native_next_due=state.native_next_due,
            native_pending_ready=state.native_pending_ready,
            lod_next_due=state.lod_next_due,
            lod_pending_ready=state.lod_pending_ready,
            current_lod_period=state.current_lod_period,
            native_deferrals=state.native_deferrals,
            lod_deferrals=state.lod_deferrals,
            native_recovery_admissions=state.native_recovery_admissions,
            lod_recovery_admissions=state.lod_recovery_admissions,
            native_pending_deferral_ordinal=state.native_pending_deferral_ordinal,
            lod_pending_deferral_ordinal=state.lod_pending_deferral_ordinal,
            native_last_recovered_deferral_ordinal=state.native_last_recovered_deferral_ordinal,
            native_last_recovery_ordinal=state.native_last_recovery_ordinal,
            lod_last_recovered_deferral_ordinal=state.lod_last_recovered_deferral_ordinal,
            lod_last_recovery_ordinal=state.lod_last_recovery_ordinal,
            lod_pending_deferral_period=state.lod_pending_deferral_period,
            lod_last_recovered_deferral_period=state.lod_last_recovered_deferral_period,
        )

    detached_phase_assignments: dict[
        TacticalAttachmentIdentity,
        TacticalNativePhaseAssignment,
    ] = {}
    for assignment in phase_assignments:
        ident = assignment.identity
        src_id = id(ident)
        cached_src = src_id_get(src_id)
        if cached_src is not None and cached_src[0] is ident:
            identity = cached_src[1]
        else:
            r_side = ident.reporting_side
            r_obs = ident.observer_unit_id
            r_idx = ident.source_equipment_index
            r_sen = ident.sensor_id
            r_role = ident.modeled_role
            key = (r_side, r_obs, r_idx, r_sen, r_role)
            identity = ident_get(key)
            if identity is None:
                if (
                    t(ident) is ident_cls
                    and t(r_side) is str_
                    and r_side in v_ids
                    and t(r_obs) is str_
                    and r_obs in v_ids
                    and t(r_idx) is int_
                    and 0 <= r_idx <= u64_max
                    and t(r_sen) is str_
                    and r_sen in v_ids
                    and t(r_role) is str_
                    and r_role in v_ids
                ):
                    identity = new_obj(ident_cls)
                    att_s_side(identity, r_side)
                    att_s_obs(identity, r_obs)
                    att_s_idx(identity, r_idx)
                    att_s_sen(identity, r_sen)
                    att_s_role(identity, r_role)
                else:
                    identity = ident_cls(
                        reporting_side=r_side,
                        observer_unit_id=r_obs,
                        source_equipment_index=r_idx,
                        sensor_id=r_sen,
                        modeled_role=r_role,
                    )
                detached_identities[key] = identity
            ident_by_src_id[src_id] = (ident, identity)
        if t(assignment) is assign_cls:
            a_np = assignment.native_period
            a_na = assignment.native_assignment_ordinal
            a_nr = assignment.native_phase_residue
            if (
                t(a_np) is int_
                and 0 < a_np <= u64_max
                and t(a_na) is int_
                and 0 <= a_na <= u64_max
                and t(a_nr) is int_
                and a_nr == a_na % a_np
            ):
                da = new_obj(assign_cls)
                as_s_ident(da, identity)
                as_s_np(da, a_np)
                as_s_na(da, a_na)
                as_s_nr(da, a_nr)
                detached_phase_assignments[identity] = da
                continue
        detached_phase_assignments[identity] = assign_cls(
            identity=identity,
            native_period=assignment.native_period,
            native_assignment_ordinal=assignment.native_assignment_ordinal,
            native_phase_residue=assignment.native_phase_residue,
        )
    return detached_states, detached_phase_assignments


class TacticalCadenceScheduler:
    """Own deterministic attachment readiness for committed FOW intervals."""

    _STATE_KEYS = frozenset(
        {
            "schema_version",
            "committed_ordinal",
            "complete_from_tick_zero",
            "attachments",
            "native_phase_assignments",
            "native_phase_assignments_sha256",
        }
    )

    def __init__(self, *, complete_from_tick_zero: bool = True) -> None:
        self._complete_from_tick_zero = _require_bool(
            complete_from_tick_zero,
            label="cadence complete_from_tick_zero",
        )
        self._committed_ordinal = 0
        self._states: Mapping[
            TacticalAttachmentIdentity,
            TacticalCadenceAttachmentState,
        ] = {}
        self._phase_assignments: Mapping[
            TacticalAttachmentIdentity,
            TacticalNativePhaseAssignment,
        ] = {}
        self._owner_token = object()
        self._active_plan: TacticalCadencePlan | None = None
        self._active_plan_fingerprint: str | None = None
        self._active_plan_binding: (
            tuple[
                TacticalCadencePlan,
                object,
                str,
            ]
            | None
        ) = None
        self._prepared_commit: TacticalCadenceCommitPlan | None = None
        self._prepared_commit_payload: _TacticalCadenceCommitPayload | None = None
        self._prepared_commit_bindings: tuple[object, ...] = ()
        self._poisoned = False

    @property
    def committed_ordinal(self) -> int:
        """Return the next all-side tactical interval ordinal."""
        return self._committed_ordinal

    @property
    def complete_from_tick_zero(self) -> bool:
        """Return whether cadence history begins at fresh runtime tick zero."""
        return self._complete_from_tick_zero

    @property
    def has_active_interval(self) -> bool:
        """Return whether a complete-roster transaction is active."""
        return self._active_plan is not None

    @property
    def poisoned(self) -> bool:
        """Return whether a failed transaction has poisoned this scheduler."""
        return self._poisoned

    @property
    def attachment_states(self) -> tuple[TacticalCadenceAttachmentState, ...]:
        """Return immutable committed attachment states in canonical order."""
        return tuple(self._states.values())

    @property
    def phase_assignments(self) -> tuple[TacticalNativePhaseAssignment, ...]:
        """Return all committed assignments, including retired identities."""
        return _canonical_phase_assignments(self._phase_assignments.values())

    def state_for(
        self,
        identity: TacticalAttachmentIdentity,
    ) -> TacticalCadenceAttachmentState:
        """Return one committed attachment state."""
        if type(identity) is not TacticalAttachmentIdentity:
            raise ValueError("identity must be a TacticalAttachmentIdentity")
        return self._states[identity]

    def _validate_checkpoint_boundary(self) -> None:
        if self._active_plan is not None:
            raise RuntimeError(
                "cadence checkpoint is unavailable during an active interval",
            )
        if self._poisoned:
            raise RuntimeError(
                "cadence checkpoint is unavailable after a poisoned interval",
            )

    def _active_interval_binding_for_owner(
        self,
        plan: object,
    ) -> tuple[TacticalCadencePlan, object, str]:
        """Return the exact manager-private binding for one active plan.

        The binding is intentionally an O(1) authority check for trusted
        staging owners.  The full active-plan content seal remains mandatory
        at cadence prepare and final outer validation boundaries.
        """
        if self._poisoned:
            raise RuntimeError("cadence scheduler is poisoned")
        if type(plan) is not TacticalCadencePlan:
            raise TypeError("plan must be a TacticalCadencePlan")
        if plan._owner_token is not self._owner_token:
            raise ValueError("cadence plan belongs to another scheduler")
        if self._active_plan is not plan:
            raise ValueError("cadence plan is stale or is not active")
        binding = self._active_plan_binding
        if (
            binding is None
            or binding[0] is not plan
            or binding[1] is not self._owner_token
            or binding[2] is not self._active_plan_fingerprint
        ):
            raise ValueError("cadence plan binding is stale or invalid")
        return binding

    def _validate_active_plan(self, plan: object) -> TacticalCadencePlan:
        binding = self._active_interval_binding_for_owner(plan)
        if _interval_plan_fingerprint(binding[0]) != binding[2]:
            raise ValueError("cadence plan was mutated after staging")
        return binding[0]

    def validate_interval_plan(self, plan: TacticalCadencePlan) -> None:
        """Preflight one owner-bound active interval without mutation."""
        self._validate_active_plan(plan)

    def stage_interval(
        self,
        complete_roster: Iterable[TacticalCadenceAttachment],
    ) -> TacticalCadencePlan:
        """Stage one complete all-side roster without mutating cadence state."""
        if self._poisoned:
            raise RuntimeError("cadence scheduler is poisoned")
        if self._active_plan is not None:
            raise RuntimeError("a cadence interval is already active")
        ordinal = self._committed_ordinal
        if ordinal == _U64_MAX:
            raise ValueError("cadence committed ordinal is exhausted")

        requests_raw = tuple(complete_roster)
        seen_identities: set[TacticalAttachmentIdentity] = set()
        seen_add = seen_identities.add
        keyed_requests: list[tuple[tuple[str, str, int, str, str], TacticalCadenceAttachment]] = []
        append_kr = keyed_requests.append
        att_req_cls = TacticalCadenceAttachment
        t = type
        for request in requests_raw:
            if t(request) is not att_req_cls:
                raise ValueError(
                    "complete cadence roster contains an invalid attachment",
                )
            ident = request.identity
            if ident in seen_identities:
                raise ValueError("complete cadence roster contains duplicate identities")
            seen_add(ident)
            append_kr(
                (
                    (
                        ident.reporting_side,
                        ident.observer_unit_id,
                        ident.source_equipment_index,
                        ident.sensor_id,
                        ident.modeled_role,
                    ),
                    request,
                )
            )
        keyed_requests.sort(key=lambda pair: pair[0])
        requests = tuple(pair[1] for pair in keyed_requests)

        new_obj = _NEW_OBJ
        ident_cls = TacticalAttachmentIdentity
        att_s_side = _ATT_SET_SIDE
        att_s_obs = _ATT_SET_OBS
        att_s_idx = _ATT_SET_IDX
        att_s_sen = _ATT_SET_SEN
        att_s_role = _ATT_SET_ROLE
        str_ = str
        int_ = int
        bool_ = bool
        u64_max = _U64_MAX
        v_ids = _VERIFIED_ASCII_IDS
        plan_identities: dict[TacticalAttachmentIdentity, TacticalAttachmentIdentity] = {}
        for request in requests:
            r_ident = request.identity
            rs = r_ident.reporting_side
            ro = r_ident.observer_unit_id
            ri = r_ident.source_equipment_index
            rse = r_ident.sensor_id
            rro = r_ident.modeled_role
            if (
                t(r_ident) is ident_cls
                and t(rs) is str_
                and rs in v_ids
                and t(ro) is str_
                and ro in v_ids
                and t(ri) is int_
                and 0 <= ri <= u64_max
                and t(rse) is str_
                and rse in v_ids
                and t(rro) is str_
                and rro in v_ids
            ):
                det = new_obj(ident_cls)
                att_s_side(det, rs)
                att_s_obs(det, ro)
                att_s_idx(det, ri)
                att_s_sen(det, rse)
                att_s_role(det, rro)
                plan_identities[r_ident] = det
            else:
                plan_identities[r_ident] = _detached_attachment_identity(r_ident)
        staged_assignments: dict[
            TacticalAttachmentIdentity,
            TacticalNativePhaseAssignment,
        ] = {}
        next_group_ordinal: dict[tuple[str, str, str, int], int] = {}
        assign_cls = TacticalNativePhaseAssignment
        state_cls = TacticalCadenceAttachmentState
        dec_cls = TacticalCadenceDecision
        as_s_ident = _AS_SET_IDENT
        as_s_np = _AS_SET_NP
        as_s_na = _AS_SET_NA
        as_s_nr = _AS_SET_NR
        for assignment in self._phase_assignments.values():
            a_ident = assignment.identity
            plan_identity = plan_identities.get(a_ident)
            if plan_identity is None:
                plan_identity = _detached_attachment_identity(a_ident)
            a_period = assignment.native_period
            a_ord = assignment.native_assignment_ordinal
            a_res = assignment.native_phase_residue
            if (
                t(a_period) is int_
                and 0 < a_period <= u64_max
                and t(a_ord) is int_
                and 0 <= a_ord <= u64_max
                and t(a_res) is int_
                and a_res == a_ord % a_period
            ):
                new_as = new_obj(assign_cls)
                as_s_ident(new_as, plan_identity)
                as_s_np(new_as, a_period)
                as_s_na(new_as, a_ord)
                as_s_nr(new_as, a_res)
                staged_assignments[plan_identity] = new_as
            else:
                staged_assignments[plan_identity] = assign_cls(
                    identity=plan_identity,
                    native_period=a_period,
                    native_assignment_ordinal=a_ord,
                    native_phase_residue=a_res,
                )
            candidate = _checked_add(
                a_ord,
                1,
                label="native phase group assignment ordinal",
            )
            gkey = (a_ident.reporting_side, a_ident.sensor_id, a_ident.modeled_role, a_period)
            prev_ord = next_group_ordinal.get(gkey, 0)
            if candidate > prev_ord:
                next_group_ordinal[gkey] = candidate
        for request in requests:
            plan_identity = plan_identities[request.identity]
            assignment = staged_assignments.get(plan_identity)
            if assignment is not None:
                if assignment.native_period != request.native_period:
                    raise ValueError(
                        "native cadence period changed for an assigned attachment",
                    )
                continue
            r_ident = request.identity
            r_period = request.native_period
            gkey = (r_ident.reporting_side, r_ident.sensor_id, r_ident.modeled_role, r_period)
            assignment_ordinal = next_group_ordinal.get(gkey, 0)
            if t(r_period) is int_ and 0 < r_period <= u64_max and t(assignment_ordinal) is int_ and 0 <= assignment_ordinal <= u64_max:
                new_as = new_obj(assign_cls)
                as_s_ident(new_as, plan_identity)
                as_s_np(new_as, r_period)
                as_s_na(new_as, assignment_ordinal)
                as_s_nr(new_as, assignment_ordinal % r_period)
                assignment = new_as
            else:
                assignment = assign_cls(
                    identity=plan_identity,
                    native_period=r_period,
                    native_assignment_ordinal=assignment_ordinal,
                    native_phase_residue=assignment_ordinal % r_period,
                )
            staged_assignments[plan_identity] = assignment
            next_group_ordinal[gkey] = _checked_add(
                assignment_ordinal,
                1,
                label="native phase group assignment ordinal",
            )

        decisions: list[TacticalCadenceDecision] = []
        staged_states: list[TacticalCadenceAttachmentState] = []
        decisions_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceDecision] = {}
        states_by_identity: dict[TacticalAttachmentIdentity, TacticalCadenceAttachmentState] = {}
        append_decision = decisions.append
        append_state = staged_states.append
        states_get = self._states.get
        st_s_ident = _ST_SET_IDENT
        st_s_np = _ST_SET_NP
        st_s_na = _ST_SET_NA
        st_s_nr = _ST_SET_NR
        st_s_la = _ST_SET_LA
        st_s_ndue = _ST_SET_NDUE
        st_s_npre = _ST_SET_NPRE
        st_s_ldue = _ST_SET_LDUE
        st_s_lpre = _ST_SET_LPRE
        st_s_clp = _ST_SET_CLP
        st_s_ndef = _ST_SET_NDEF
        st_s_ldef = _ST_SET_LDEF
        st_s_nrec = _ST_SET_NREC
        st_s_lrec = _ST_SET_LREC
        st_s_npend = _ST_SET_NPEND
        st_s_lpend = _ST_SET_LPEND
        st_s_nldef = _ST_SET_NLDEF
        st_s_nlrec = _ST_SET_NLREC
        st_s_lldef = _ST_SET_LLDEF
        st_s_llrec = _ST_SET_LLREC
        st_s_lpper = _ST_SET_LPPER
        st_s_llper = _ST_SET_LLPER
        dec_s_ident = _DEC_SET_IDENT
        dec_s_np = _DEC_SET_NP
        dec_s_na = _DEC_SET_NA
        dec_s_nr = _DEC_SET_NR
        dec_s_lp = _DEC_SET_LP
        dec_s_nready = _DEC_SET_NREADY
        dec_s_lready = _DEC_SET_LREADY
        dec_s_op = _DEC_SET_OP
        dec_s_adm = _DEC_SET_ADM
        dec_s_fc = _DEC_SET_FC
        dec_s_disp = _DEC_SET_DISP
        dec_s_rec = _DEC_SET_REC
        for request in requests:
            plan_identity = plan_identities[request.identity]
            assignment = staged_assignments[plan_identity]
            existing = states_get(request.identity)
            first_cycle = existing is None
            r_nper = request.native_period
            r_lper = request.lod_period
            r_op = request.operational
            a_ord = assignment.native_assignment_ordinal
            a_res = assignment.native_phase_residue
            if existing is None:
                native_next_due = _next_phase_deadline(
                    ordinal=ordinal,
                    period=r_nper,
                    residue=a_res,
                    label="new attachment native deadline",
                )
                lod_next_due = _checked_add(
                    ordinal,
                    r_lper,
                    label="new attachment LOD deadline",
                )
                native_ready = True
                lod_ready = True
                current_lod_period = r_lper
                last_admission_ordinal: int | None = None
                native_deferrals = 0
                lod_deferrals = 0
                native_recovery_admissions = 0
                lod_recovery_admissions = 0
                native_pending_deferral_ordinal: int | None = None
                lod_pending_deferral_ordinal: int | None = None
                native_last_recovered_deferral_ordinal: int | None = None
                native_last_recovery_ordinal: int | None = None
                lod_last_recovered_deferral_ordinal: int | None = None
                lod_last_recovery_ordinal: int | None = None
                lod_pending_deferral_period: int | None = None
                lod_last_recovered_deferral_period: int | None = None
            else:
                if existing.native_period != r_nper:
                    raise ValueError(
                        "native cadence period changed for an existing attachment",
                    )
                if (
                    existing.native_assignment_ordinal != a_ord
                    or existing.native_phase_residue != a_res
                ):
                    raise RuntimeError(
                        "committed cadence state disagrees with its phase assignment",
                    )
                last_admission_ordinal = existing.last_admission_ordinal
                old_lod_period = existing.current_lod_period
                lod_next_due = existing.lod_next_due
                if r_lper != old_lod_period:
                    last_adm_base = ordinal if last_admission_ordinal is None else last_admission_ordinal
                    admission_deadline = _checked_add(
                        last_adm_base,
                        r_lper,
                        label="LOD period-change admission deadline",
                    )
                    if r_lper < old_lod_period:
                        next_interval = _checked_add(
                            ordinal,
                            1,
                            label="LOD promotion interval",
                        )
                        lod_next_due = min(
                            lod_next_due,
                            max(next_interval, admission_deadline),
                        )
                    else:
                        lod_next_due = max(lod_next_due, admission_deadline)
                current_lod_period = r_lper
                native_ready = existing.native_pending_ready
                native_next_due = existing.native_next_due
                if ordinal >= native_next_due:
                    native_ready = True
                    native_next_due = _advance_deadline(
                        deadline=native_next_due,
                        period=r_nper,
                        ordinal=ordinal,
                        label="native cadence deadline",
                    )
                lod_ready = existing.lod_pending_ready
                if ordinal >= lod_next_due:
                    lod_ready = True
                    lod_next_due = _advance_deadline(
                        deadline=lod_next_due,
                        period=current_lod_period,
                        ordinal=ordinal,
                        label="LOD cadence deadline",
                    )
                native_deferrals = existing.native_deferrals
                lod_deferrals = existing.lod_deferrals
                native_recovery_admissions = existing.native_recovery_admissions
                lod_recovery_admissions = existing.lod_recovery_admissions
                native_pending_deferral_ordinal = existing.native_pending_deferral_ordinal
                lod_pending_deferral_ordinal = existing.lod_pending_deferral_ordinal
                native_last_recovered_deferral_ordinal = existing.native_last_recovered_deferral_ordinal
                native_last_recovery_ordinal = existing.native_last_recovery_ordinal
                lod_last_recovered_deferral_ordinal = existing.lod_last_recovered_deferral_ordinal
                lod_last_recovery_ordinal = existing.lod_last_recovery_ordinal
                lod_pending_deferral_period = existing.lod_pending_deferral_period
                lod_last_recovered_deferral_period = existing.lod_last_recovered_deferral_period

            if not r_op:
                disposition = TacticalCadenceDisposition.OFFLINE
                admitted = False
                native_pending_ready = native_ready
                lod_pending_ready = lod_ready
                recoveries: tuple[TacticalCadenceRecovery, ...] = ()
            elif native_ready and lod_ready:
                disposition = TacticalCadenceDisposition.ADMITTED
                admitted = True
                last_admission_ordinal = ordinal
                native_pending_ready = False
                lod_pending_ready = False
                if native_pending_deferral_ordinal is None and lod_pending_deferral_ordinal is None:
                    recoveries = ()
                else:
                    rec_list: list[TacticalCadenceRecovery] = []
                    if native_pending_deferral_ordinal is not None:
                        rec_list.append(
                            TacticalCadenceRecovery(
                                axis=TacticalCadenceRecoveryAxis.NATIVE,
                                deferral_ordinal=native_pending_deferral_ordinal,
                                admission_ordinal=ordinal,
                                deferral_period=r_nper,
                            ),
                        )
                        native_recovery_admissions = _checked_add(
                            native_recovery_admissions,
                            1,
                            label="native cadence recovery admissions",
                        )
                        native_last_recovered_deferral_ordinal = native_pending_deferral_ordinal
                        native_last_recovery_ordinal = ordinal
                        native_pending_deferral_ordinal = None
                    if lod_pending_deferral_ordinal is not None:
                        if lod_pending_deferral_period is None:  # pragma: no cover
                            raise RuntimeError("LOD pending recovery lacks its origin period")
                        rec_list.append(
                            TacticalCadenceRecovery(
                                axis=TacticalCadenceRecoveryAxis.LOD,
                                deferral_ordinal=lod_pending_deferral_ordinal,
                                admission_ordinal=ordinal,
                                deferral_period=lod_pending_deferral_period,
                            ),
                        )
                        lod_recovery_admissions = _checked_add(
                            lod_recovery_admissions,
                            1,
                            label="LOD cadence recovery admissions",
                        )
                        lod_last_recovered_deferral_ordinal = lod_pending_deferral_ordinal
                        lod_last_recovery_ordinal = ordinal
                        lod_last_recovered_deferral_period = lod_pending_deferral_period
                        lod_pending_deferral_ordinal = None
                        lod_pending_deferral_period = None
                    recoveries = tuple(rec_list)
            else:
                admitted = False
                native_pending_ready = native_ready
                lod_pending_ready = lod_ready
                recoveries = ()
                if not native_ready and not lod_ready:
                    disposition = TacticalCadenceDisposition.DEFERRED_BOTH
                    native_deferrals = _checked_add(
                        native_deferrals,
                        1,
                        label="native cadence deferrals",
                    )
                    if native_pending_deferral_ordinal is None:
                        native_pending_deferral_ordinal = ordinal
                    lod_deferrals = _checked_add(
                        lod_deferrals,
                        1,
                        label="LOD cadence deferrals",
                    )
                    if lod_pending_deferral_ordinal is None:
                        lod_pending_deferral_ordinal = ordinal
                        lod_pending_deferral_period = current_lod_period
                elif not native_ready:
                    disposition = TacticalCadenceDisposition.DEFERRED_NATIVE
                    native_deferrals = _checked_add(
                        native_deferrals,
                        1,
                        label="native cadence deferrals",
                    )
                    if native_pending_deferral_ordinal is None:
                        native_pending_deferral_ordinal = ordinal
                else:
                    disposition = TacticalCadenceDisposition.DEFERRED_LOD
                    lod_deferrals = _checked_add(
                        lod_deferrals,
                        1,
                        label="LOD cadence deferrals",
                    )
                    if lod_pending_deferral_ordinal is None:
                        lod_pending_deferral_ordinal = ordinal
                        lod_pending_deferral_period = current_lod_period

            if (
                not recoveries
                and t(r_nper) is int_
                and 0 < r_nper <= u64_max
                and t(r_lper) is int_
                and 0 < r_lper <= u64_max
                and t(a_ord) is int_
                and 0 <= a_ord <= u64_max
                and t(a_res) is int_
                and a_res == a_ord % r_nper
                and (last_admission_ordinal is None or (t(last_admission_ordinal) is int_ and 0 <= last_admission_ordinal <= u64_max))
                and t(r_op) is bool_
                and t(native_ready) is bool_
                and t(lod_ready) is bool_
                and native_pending_deferral_ordinal is None
                and lod_pending_deferral_ordinal is None
                and native_last_recovered_deferral_ordinal is None
                and native_last_recovery_ordinal is None
                and lod_last_recovered_deferral_ordinal is None
                and lod_last_recovery_ordinal is None
                and lod_pending_deferral_period is None
                and lod_last_recovered_deferral_period is None
                and t(native_deferrals) is int_
                and native_deferrals == 0
                and t(lod_deferrals) is int_
                and lod_deferrals == 0
                and t(native_recovery_admissions) is int_
                and native_recovery_admissions == 0
                and t(lod_recovery_admissions) is int_
                and lod_recovery_admissions == 0
                and t(native_next_due) is int_
                and 0 <= native_next_due <= u64_max
                and t(lod_next_due) is int_
                and 0 <= lod_next_due <= u64_max
            ):
                state = new_obj(state_cls)
                st_s_ident(state, plan_identity)
                st_s_np(state, r_nper)
                st_s_na(state, a_ord)
                st_s_nr(state, a_res)
                st_s_la(state, last_admission_ordinal)
                st_s_ndue(state, native_next_due)
                st_s_npre(state, native_pending_ready)
                st_s_ldue(state, lod_next_due)
                st_s_lpre(state, lod_pending_ready)
                st_s_clp(state, current_lod_period)
                st_s_ndef(state, 0)
                st_s_ldef(state, 0)
                st_s_nrec(state, 0)
                st_s_lrec(state, 0)
                st_s_npend(state, None)
                st_s_lpend(state, None)
                st_s_nldef(state, None)
                st_s_nlrec(state, None)
                st_s_lldef(state, None)
                st_s_llrec(state, None)
                st_s_lpper(state, None)
                st_s_llper(state, None)
                decision = new_obj(dec_cls)
                dec_s_ident(decision, plan_identity)
                dec_s_np(decision, r_nper)
                dec_s_na(decision, a_ord)
                dec_s_nr(decision, a_res)
                dec_s_lp(decision, r_lper)
                dec_s_nready(decision, native_ready)
                dec_s_lready(decision, lod_ready)
                dec_s_op(decision, r_op)
                dec_s_adm(decision, admitted)
                dec_s_fc(decision, first_cycle)
                dec_s_disp(decision, disposition)
                dec_s_rec(decision, ())
            else:
                state = state_cls(
                    identity=plan_identity,
                    native_period=r_nper,
                    native_assignment_ordinal=a_ord,
                    native_phase_residue=a_res,
                    last_admission_ordinal=last_admission_ordinal,
                    native_next_due=native_next_due,
                    native_pending_ready=native_pending_ready,
                    lod_next_due=lod_next_due,
                    lod_pending_ready=lod_pending_ready,
                    current_lod_period=current_lod_period,
                    native_deferrals=native_deferrals,
                    lod_deferrals=lod_deferrals,
                    native_recovery_admissions=native_recovery_admissions,
                    lod_recovery_admissions=lod_recovery_admissions,
                    native_pending_deferral_ordinal=native_pending_deferral_ordinal,
                    lod_pending_deferral_ordinal=lod_pending_deferral_ordinal,
                    native_last_recovered_deferral_ordinal=native_last_recovered_deferral_ordinal,
                    native_last_recovery_ordinal=native_last_recovery_ordinal,
                    lod_last_recovered_deferral_ordinal=lod_last_recovered_deferral_ordinal,
                    lod_last_recovery_ordinal=lod_last_recovery_ordinal,
                    lod_pending_deferral_period=lod_pending_deferral_period,
                    lod_last_recovered_deferral_period=lod_last_recovered_deferral_period,
                )
                decision = dec_cls(
                    identity=plan_identity,
                    native_period=r_nper,
                    native_assignment_ordinal=a_ord,
                    native_phase_residue=a_res,
                    lod_period=r_lper,
                    native_ready=native_ready,
                    lod_ready=lod_ready,
                    operational=r_op,
                    admitted=admitted,
                    first_cycle=first_cycle,
                    disposition=disposition,
                    recoveries=recoveries,
                )
            append_decision(decision)
            append_state(state)
            decisions_by_identity[plan_identity] = decision
            states_by_identity[plan_identity] = state

        plan = new_obj(TacticalCadencePlan)
        _PLAN_SET_ORD(plan, ordinal)
        _PLAN_SET_DEC(plan, tuple(decisions))
        _PLAN_SET_WIT(plan, ())
        _PLAN_SET_ST(plan, tuple(staged_states))
        _PLAN_SET_PA(plan, _canonical_phase_assignments(staged_assignments.values()))
        _PLAN_SET_OWN(plan, self._owner_token)
        _PLAN_SET_DBI(plan, decisions_by_identity)
        _PLAN_SET_SBI(plan, states_by_identity)
        self._active_plan = plan
        fingerprint = _interval_plan_fingerprint(plan)
        self._active_plan_fingerprint = fingerprint
        self._active_plan_binding = (
            plan,
            self._owner_token,
            fingerprint,
        )
        self._prepared_commit = None
        self._prepared_commit_payload = None
        self._prepared_commit_bindings = ()
        return plan

    def stage_witness_promotions(
        self,
        plan: TacticalCadencePlan,
        observers: Iterable[TacticalObserverIdentity],
    ) -> TacticalCadencePlan:
        """Stage period-one next-interval LOD promotion for live witnesses."""
        plan = self._validate_active_plan(plan)
        if self._prepared_commit is not None:
            raise RuntimeError("cadence interval commit was already prepared")
        raw_observers = tuple(observers)
        if any(type(observer) is not TacticalObserverIdentity for observer in raw_observers):
            raise ValueError("witness promotions contain an invalid observer")
        requested = frozenset(raw_observers)
        matched: set[TacticalObserverIdentity] = set()
        staged_states: list[TacticalCadenceAttachmentState] = []
        for state in plan.staged_states:
            observer = state.identity.observer
            if observer in requested:
                matched.add(observer)
                state = _apply_lod_period_change(
                    state,
                    new_period=1,
                    ordinal=plan.ordinal,
                )
            staged_states.append(state)
        missing = requested - matched
        if missing:
            missing_text = ", ".join(
                f"{observer.reporting_side}/{observer.observer_unit_id}"
                for observer in sorted(missing, key=TacticalObserverIdentity.sort_key)
            )
            raise ValueError(
                f"witness promotion references absent observers: {missing_text}",
            )
        promoted = tuple(
            sorted(
                set(plan.witness_promoted_observers) | requested,
                key=TacticalObserverIdentity.sort_key,
            )
        )
        updated_states_by_identity = dict(plan._states_by_identity)
        for state in staged_states:
            updated_states_by_identity[state.identity] = state
        updated = _NEW_OBJ(TacticalCadencePlan)
        _PLAN_SET_ORD(updated, plan.ordinal)
        _PLAN_SET_DEC(updated, plan.decisions)
        _PLAN_SET_WIT(updated, promoted)
        _PLAN_SET_ST(updated, tuple(staged_states))
        _PLAN_SET_PA(updated, plan._staged_phase_assignments)
        _PLAN_SET_OWN(updated, plan._owner_token)
        _PLAN_SET_DBI(updated, dict(plan._decisions_by_identity))
        _PLAN_SET_SBI(updated, updated_states_by_identity)
        self._active_plan = updated
        fingerprint = _interval_plan_fingerprint(updated)
        self._active_plan_fingerprint = fingerprint
        self._active_plan_binding = (
            updated,
            self._owner_token,
            fingerprint,
        )
        return updated

    def stage_observation_readiness(
        self,
        plan: TacticalCadencePlan,
        *,
        native_ready_attachments: Iterable[TacticalAttachmentIdentity] = (),
        lod_ready_attachments: Iterable[TacticalAttachmentIdentity] = (),
    ) -> TacticalCadencePlan:
        """Stage observer-local next-interval readiness from committed interval outcomes.

        Native readiness supports search/acquisition retention (zero witnesses)
        and M/N track-confirmation revisit (Blackman & Popoli 1999 §6.3; Skolnik
        2008 §1.5) while preserving phase residues and due-ordinal invariants.
        LOD readiness preserves full-rate tracking on specific non-ACTIVE
        attachments that produced live detection witnesses without promoting
        unrelated non-detecting attachments on the same platform.
        """
        plan = self._validate_active_plan(plan)
        if self._prepared_commit is not None:
            raise RuntimeError("cadence interval commit was already prepared")
        raw_native = tuple(native_ready_attachments)
        raw_lod = tuple(lod_ready_attachments)
        if any(type(identity) is not TacticalAttachmentIdentity for identity in raw_native):
            raise ValueError("native_ready_attachments contains an invalid attachment identity")
        if any(type(identity) is not TacticalAttachmentIdentity for identity in raw_lod):
            raise ValueError("lod_ready_attachments contains an invalid attachment identity")
        requested_native = frozenset(raw_native)
        requested_lod = frozenset(raw_lod)
        if not requested_native and not requested_lod:
            return plan

        matched_native: set[TacticalAttachmentIdentity] = set()
        matched_lod: set[TacticalAttachmentIdentity] = set()
        staged_states: list[TacticalCadenceAttachmentState] = []
        updated_states_by_identity = dict(plan._states_by_identity)
        new_obj = _NEW_OBJ
        state_cls = TacticalCadenceAttachmentState
        st_s_ident = _ST_SET_IDENT
        st_s_np = _ST_SET_NP
        st_s_na = _ST_SET_NA
        st_s_nr = _ST_SET_NR
        st_s_la = _ST_SET_LA
        st_s_ndue = _ST_SET_NDUE
        st_s_npre = _ST_SET_NPRE
        st_s_ldue = _ST_SET_LDUE
        st_s_lpre = _ST_SET_LPRE
        st_s_clp = _ST_SET_CLP
        st_s_ndef = _ST_SET_NDEF
        st_s_ldef = _ST_SET_LDEF
        st_s_nrec = _ST_SET_NREC
        st_s_lrec = _ST_SET_LREC
        st_s_npend = _ST_SET_NPEND
        st_s_lpend = _ST_SET_LPEND
        st_s_nldef = _ST_SET_NLDEF
        st_s_nlrec = _ST_SET_NLREC
        st_s_lldef = _ST_SET_LLDEF
        st_s_llrec = _ST_SET_LLREC
        st_s_lpper = _ST_SET_LPPER
        st_s_llper = _ST_SET_LLPER
        append_state = staged_states.append
        for state in plan.staged_states:
            s_ident = state.identity
            want_native = s_ident in requested_native
            want_lod = s_ident in requested_lod
            if want_native:
                matched_native.add(s_ident)
            if want_lod:
                matched_lod.add(s_ident)
            if (want_native and not state.native_pending_ready) or (want_lod and not state.lod_pending_ready):
                new_state = new_obj(state_cls)
                st_s_ident(new_state, s_ident)
                st_s_np(new_state, state.native_period)
                st_s_na(new_state, state.native_assignment_ordinal)
                st_s_nr(new_state, state.native_phase_residue)
                st_s_la(new_state, state.last_admission_ordinal)
                st_s_ndue(new_state, state.native_next_due)
                st_s_npre(new_state, True if want_native else state.native_pending_ready)
                st_s_ldue(new_state, state.lod_next_due)
                st_s_lpre(new_state, True if want_lod else state.lod_pending_ready)
                st_s_clp(new_state, state.current_lod_period)
                st_s_ndef(new_state, state.native_deferrals)
                st_s_ldef(new_state, state.lod_deferrals)
                st_s_nrec(new_state, state.native_recovery_admissions)
                st_s_lrec(new_state, state.lod_recovery_admissions)
                st_s_npend(new_state, state.native_pending_deferral_ordinal)
                st_s_lpend(new_state, state.lod_pending_deferral_ordinal)
                st_s_nldef(new_state, state.native_last_recovered_deferral_ordinal)
                st_s_nlrec(new_state, state.native_last_recovery_ordinal)
                st_s_lldef(new_state, state.lod_last_recovered_deferral_ordinal)
                st_s_llrec(new_state, state.lod_last_recovery_ordinal)
                st_s_lpper(new_state, state.lod_pending_deferral_period)
                st_s_llper(new_state, state.lod_last_recovered_deferral_period)
                state = new_state
                updated_states_by_identity[s_ident] = state
            append_state(state)

        missing = (requested_native - matched_native) | (requested_lod - matched_lod)
        if missing:
            missing_text = ", ".join(
                f"{item.reporting_side}/{item.observer_unit_id}/{item.source_equipment_index}/{item.sensor_id}"
                for item in sorted(missing, key=TacticalAttachmentIdentity.sort_key)
            )
            raise ValueError(
                f"observation readiness references absent attachments: {missing_text}",
            )
        updated = new_obj(TacticalCadencePlan)
        _PLAN_SET_ORD(updated, plan.ordinal)
        _PLAN_SET_DEC(updated, plan.decisions)
        _PLAN_SET_WIT(updated, plan.witness_promoted_observers)
        _PLAN_SET_ST(updated, tuple(staged_states))
        _PLAN_SET_PA(updated, plan._staged_phase_assignments)
        _PLAN_SET_OWN(updated, plan._owner_token)
        _PLAN_SET_DBI(updated, dict(plan._decisions_by_identity))
        _PLAN_SET_SBI(updated, updated_states_by_identity)
        self._active_plan = updated
        fingerprint = _interval_plan_fingerprint(updated)
        self._active_plan_fingerprint = fingerprint
        self._active_plan_binding = (
            updated,
            self._owner_token,
            fingerprint,
        )
        return updated

    def prepare_interval_commit(
        self,
        plan: TacticalCadencePlan,
    ) -> TacticalCadenceCommitPlan:
        """Materialize a cadence commit without changing live state."""
        plan = self._validate_active_plan(plan)
        if self._prepared_commit is not None:
            raise RuntimeError("cadence interval commit was already prepared")
        prepared = TacticalCadenceCommitPlan(
            ordinal=plan.ordinal + 1,
            _states={state.identity: state for state in plan.staged_states},
            _phase_assignments={assignment.identity: assignment for assignment in plan.phase_assignments},
            _interval_plan=plan,
            _owner_token=self._owner_token,
            _fingerprint=f"tactical-cadence-commit:{plan.ordinal + 1}",
        )
        states, phase_assignments = _detached_cadence_state_graph(
            states=plan.staged_states,
            phase_assignments=plan.phase_assignments,
        )
        payload = _TacticalCadenceCommitPayload(
            commit_plan=prepared,
            ordinal=prepared.ordinal,
            states=MappingProxyType(states),
            phase_assignments=MappingProxyType(phase_assignments),
        )
        self._prepared_commit = prepared
        self._prepared_commit_payload = payload
        self._prepared_commit_bindings = (
            prepared.ordinal,
            prepared._states,
            prepared._phase_assignments,
            prepared._interval_plan,
            prepared._owner_token,
            prepared._fingerprint,
        )
        return prepared

    def validate_prepared_interval_commit(
        self,
        plan: TacticalCadenceCommitPlan,
    ) -> None:
        """Revalidate a commit-ready cadence plan without mutation."""
        if type(plan) is not TacticalCadenceCommitPlan:
            raise TypeError("plan must be a TacticalCadenceCommitPlan")
        self._validate_active_plan(plan._interval_plan)
        if plan._owner_token is not self._owner_token or self._prepared_commit is not plan:
            raise ValueError("cadence commit plan is foreign or stale")
        payload = self._prepared_commit_payload
        if payload is None or payload.commit_plan is not plan:
            raise ValueError("cadence commit payload is foreign or stale")
        (
            ordinal,
            states,
            phase_assignments,
            interval_plan,
            owner_token,
            handle_seal,
        ) = self._prepared_commit_bindings
        if (
            type(plan.ordinal) is not int
            or plan.ordinal != ordinal
            or plan._states is not states
            or plan._phase_assignments is not phase_assignments
            or plan._interval_plan is not interval_plan
            or plan._owner_token is not owner_token
            or plan._fingerprint is not handle_seal
        ):
            raise ValueError("cadence commit plan was mutated after preparation")

    def _commit_prevalidated_interval(
        self,
        plan: TacticalCadenceCommitPlan,
    ) -> None:
        """Publish a prevalidated cadence plan using only bounded swaps."""
        payload = self._prepared_commit_payload
        if payload is None or payload.commit_plan is not plan:  # pragma: no cover
            raise RuntimeError("validated cadence commit payload is unavailable")
        self._states = payload.states
        self._phase_assignments = payload.phase_assignments
        self._committed_ordinal = payload.ordinal
        self._active_plan = None
        self._active_plan_fingerprint = None
        self._active_plan_binding = None
        self._prepared_commit = None
        self._prepared_commit_payload = None
        self._prepared_commit_bindings = ()

    def commit_prepared_interval(
        self,
        plan: TacticalCadenceCommitPlan,
    ) -> None:
        """Validate and publish one standalone commit-ready cadence plan."""
        self.validate_prepared_interval_commit(plan)
        self._commit_prevalidated_interval(plan)

    def commit_interval(self, plan: TacticalCadencePlan) -> None:
        """Compatibility wrapper for standalone cadence publication."""
        self.commit_prepared_interval(self.prepare_interval_commit(plan))

    def abort_interval(self, plan: TacticalCadencePlan) -> None:
        """Discard staged cadence state and poison further evidence capture."""
        self._validate_active_plan(plan)
        self._active_plan = None
        self._active_plan_fingerprint = None
        self._active_plan_binding = None
        self._prepared_commit = None
        self._prepared_commit_payload = None
        self._prepared_commit_bindings = ()
        self._poisoned = True

    def get_state(self) -> dict[str, Any]:
        """Return strict JSON-compatible committed cadence state."""
        self._validate_checkpoint_boundary()
        return {
            "schema_version": CADENCE_SCHEMA_VERSION,
            "committed_ordinal": self._committed_ordinal,
            "complete_from_tick_zero": self._complete_from_tick_zero,
            "attachments": [state.get_state() for state in self.attachment_states],
            "native_phase_assignments": [assignment.get_state() for assignment in self.phase_assignments],
            "native_phase_assignments_sha256": _phase_assignments_sha256(
                self.phase_assignments,
            ),
        }

    def stage_state(self, state: object) -> TacticalCadenceRestorePlan:
        """Validate cadence checkpoint state without mutating the scheduler."""
        self._validate_checkpoint_boundary()
        if not isinstance(state, dict) or set(state) != self._STATE_KEYS:
            raise ValueError("cadence state has invalid key topology")
        schema_version = _require_u64(
            state["schema_version"],
            label="cadence schema_version",
        )
        if schema_version != CADENCE_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported cadence schema version {schema_version}",
            )
        committed_ordinal = _require_u64(
            state["committed_ordinal"],
            label="cadence committed_ordinal",
        )
        complete = _require_bool(
            state["complete_from_tick_zero"],
            label="cadence complete_from_tick_zero",
        )
        if not self._complete_from_tick_zero and complete:
            raise ValueError(
                "cadence completeness cannot be promoted after legacy restore",
            )
        raw_phase_assignments = state["native_phase_assignments"]
        if not isinstance(raw_phase_assignments, list):
            raise ValueError("native phase assignments must be a list")
        phase_assignments = tuple(
            _phase_assignment_from_state(
                raw,
                label=f"native phase assignments[{index}]",
            )
            for index, raw in enumerate(raw_phase_assignments)
        )
        _validate_phase_assignment_registry(phase_assignments)
        phase_assignments_sha256 = _require_sha256(
            state["native_phase_assignments_sha256"],
            label="native phase assignments SHA-256",
        )
        if phase_assignments_sha256 != _phase_assignments_sha256(
            phase_assignments,
        ):
            raise ValueError("native phase assignment registry digest mismatch")
        assignments_by_identity = {assignment.identity: assignment for assignment in phase_assignments}
        raw_attachments = state["attachments"]
        if not isinstance(raw_attachments, list):
            raise ValueError("cadence attachments must be a list")
        attachment_states = tuple(
            _attachment_state_from_state(
                raw,
                label=f"cadence attachments[{index}]",
            )
            for index, raw in enumerate(raw_attachments)
        )
        identities = tuple(item.identity for item in attachment_states)
        if len(set(identities)) != len(identities):
            raise ValueError("cadence state contains duplicate attachments")
        if identities != tuple(sorted(identities, key=TacticalAttachmentIdentity.sort_key)):
            raise ValueError("cadence attachments are not in canonical order")
        if committed_ordinal == 0 and (attachment_states or phase_assignments):
            raise ValueError(
                "cadence state cannot contain assignments before its first commit",
            )
        for item in attachment_states:
            assignment = assignments_by_identity.get(item.identity)
            if assignment is None:
                raise ValueError(
                    "active cadence attachment lacks a native phase assignment",
                )
            if (
                item.native_period != assignment.native_period
                or item.native_assignment_ordinal != assignment.native_assignment_ordinal
                or item.native_phase_residue != assignment.native_phase_residue
            ):
                raise ValueError(
                    "active cadence attachment disagrees with its native phase assignment",
                )
            if item.native_next_due < committed_ordinal:
                raise ValueError("native cadence deadline precedes committed ordinal")
            if item.native_next_due % item.native_period != item.native_phase_residue:
                raise ValueError("native cadence deadline has the wrong phase residue")
            if item.lod_next_due < committed_ordinal:
                raise ValueError("LOD cadence deadline precedes committed ordinal")
            if item.last_admission_ordinal is not None and item.last_admission_ordinal >= committed_ordinal:
                raise ValueError(
                    "cadence last admission must precede committed ordinal",
                )
            if item.last_admission_ordinal is not None and item.native_next_due <= item.last_admission_ordinal:
                raise ValueError(
                    "native cadence deadline must follow the last admission",
                )
            if item.last_admission_ordinal is None and (not item.native_pending_ready or not item.lod_pending_ready):
                raise ValueError(
                    "cadence state without an admission must retain readiness",
                )
            for axis, pending, recovered_deferral, recovery in (
                (
                    "native",
                    item.native_pending_deferral_ordinal,
                    item.native_last_recovered_deferral_ordinal,
                    item.native_last_recovery_ordinal,
                ),
                (
                    "LOD",
                    item.lod_pending_deferral_ordinal,
                    item.lod_last_recovered_deferral_ordinal,
                    item.lod_last_recovery_ordinal,
                ),
            ):
                if pending is not None and pending >= committed_ordinal:
                    raise ValueError(
                        f"cadence state {axis} pending deferral must precede the committed ordinal",
                    )
                if (
                    recovered_deferral is not None
                    and recovery is not None
                    and not (recovered_deferral < recovery < committed_ordinal)
                ):
                    raise ValueError(
                        f"cadence state {axis} recovery witness must satisfy deferral < admission < committed ordinal",
                    )
        plan = TacticalCadenceRestorePlan(
            schema_version=schema_version,
            committed_ordinal=committed_ordinal,
            complete_from_tick_zero=complete,
            attachment_states=attachment_states,
            phase_assignments=phase_assignments,
            phase_assignments_sha256=phase_assignments_sha256,
            _owner_token=self._owner_token,
            _fingerprint="",
        )
        return replace(plan, _fingerprint=_restore_plan_fingerprint(plan))

    def validate_restore_plan(self, plan: TacticalCadenceRestorePlan) -> None:
        """Preflight an owner-bound restore plan without publishing it."""
        self._validate_checkpoint_boundary()
        if type(plan) is not TacticalCadenceRestorePlan:
            raise TypeError("plan must be a TacticalCadenceRestorePlan")
        if plan._owner_token is not self._owner_token:
            raise ValueError("cadence restore plan belongs to another scheduler")
        expected_fingerprint = _restore_plan_fingerprint(
            replace(plan, _fingerprint=""),
        )
        if plan._fingerprint != expected_fingerprint:
            raise ValueError("cadence restore plan was mutated after staging")
        if not self._complete_from_tick_zero and plan.complete_from_tick_zero:
            raise ValueError(
                "cadence completeness cannot be promoted after legacy restore",
            )

    def _prepare_restore_commit(
        self,
        plan: TacticalCadenceRestorePlan,
    ) -> _TacticalCadenceRestorePayload:
        """Validate and detach every value needed by a restore commit."""
        self.validate_restore_plan(plan)
        states, phase_assignments = _detached_cadence_state_graph(
            states=plan.attachment_states,
            phase_assignments=plan.phase_assignments,
        )
        return _TacticalCadenceRestorePayload(
            states=states,
            phase_assignments=phase_assignments,
            committed_ordinal=plan.committed_ordinal,
            complete_from_tick_zero=plan.complete_from_tick_zero,
        )

    def _commit_prevalidated_restore(
        self,
        payload: _TacticalCadenceRestorePayload,
    ) -> None:
        """Publish one manager-private restore payload by bounded swaps."""
        self._states = payload.states
        self._phase_assignments = payload.phase_assignments
        self._committed_ordinal = payload.committed_ordinal
        self._complete_from_tick_zero = payload.complete_from_tick_zero

    def commit_state(self, plan: TacticalCadenceRestorePlan) -> None:
        """Atomically publish one owner-bound validated restore plan."""
        payload = self._prepare_restore_commit(plan)
        self._commit_prevalidated_restore(payload)

    def set_state(self, state: object) -> None:
        """Validate and atomically restore strict cadence checkpoint state."""
        self.commit_state(self.stage_state(state))


__all__ = [
    "CADENCE_SCHEMA_VERSION",
    "TacticalAttachmentIdentity",
    "TacticalCadenceAttachment",
    "TacticalCadenceAttachmentState",
    "TacticalCadenceDecision",
    "TacticalCadenceDisposition",
    "TacticalCadencePlan",
    "TacticalCadenceRecovery",
    "TacticalCadenceRecoveryAxis",
    "TacticalCadenceRestorePlan",
    "TacticalCadenceScheduler",
    "TacticalNativePhaseAssignment",
    "TacticalObserverIdentity",
]
