"""Equipment maintenance — single-authority condition, Class IX spares, repairs.

Sources & Doctrinal Basis
-------------------------
- **MIL-HDBK-217F** (*Reliability Prediction of Electronic Equipment*, U.S. DoD,
  1991/1995, Section 5 & Annex B): base MTBF 200-1000h (500h mid-range) and
  Weibull wear-out shape parameters (``k = 1.2-1.8``; ``k = 1.0`` exponential).
- **MIL-HDBK-472** (*Maintainability Prediction*, U.S. DoD, 1966/1984):
  deterministic active repair elapsed hours (``repair_time_hours``, owned by
  ``EraRuntimeContract``).
- **MIL-STD-810G** (Methods 501.5 / 502.5): extreme heat ``>= 45 C`` and cold
  ``<= -20 C`` degrade reliability by ``~1.5x``.
- **FM 4-30.31** (*Recovery and Battle Damage Assessment and Repair*, HQDA,
  2006) & **ATP 4-33** (*Maintenance Operations*, HQDA, 2019): deferred
  maintenance doubles failure hazard; BDAR prioritizes mobility and firepower;
  commanders enforce NMCS parts-wait evacuation/deadline thresholds.
- **AR 750-1** (*Army Materiel Maintenance Policy*), **DA PAM 750-8** (TAMMS),
  and **AR 700-138** (*Army Logistics Readiness and Sustainability*): Class IX
  spares mapping, NMC vs FMC status accounting, and deterministic repair work
  sequencing (NMC high-priority UND 02/05 ahead of routine PMCS UND C, oldest
  highest-priority job first).
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, model_validator

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Domain, ModuleId
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory, EquipmentItem
from stochastic_warfare.logistics.events import (
    EquipmentBreakdownEvent,
    MaintenanceCompletedEvent,
    MaintenanceStartedEvent,
)
from stochastic_warfare.logistics.supply_classes import SupplyClass

logger = get_logger(__name__)

_MAINTENANCE_SCHEMA_VERSION = 2

# Canonical Class IX supply item IDs from data/logistics/supply_items/class_ix.yaml
CLASS_IX_ITEM_GROUND = "spare_parts_ground"
CLASS_IX_ITEM_AVIATION = "spare_parts_aviation"
CLASS_IX_ITEM_NAVAL = "spare_parts_naval"
CLASS_IX_ITEM_ELECTRONICS = "spare_parts_electronics"

CANONICAL_CLASS_IX_ITEMS: frozenset[str] = frozenset({
    CLASS_IX_ITEM_GROUND,
    CLASS_IX_ITEM_AVIATION,
    CLASS_IX_ITEM_NAVAL,
    CLASS_IX_ITEM_ELECTRONICS,
})

_ELECTRONICS_CATEGORIES: frozenset[EquipmentCategory] = frozenset({
    EquipmentCategory.SENSOR,
    EquipmentCategory.COMMUNICATION,
    EquipmentCategory.NAVIGATION,
    EquipmentCategory.POWER,
})

_MOBILITY_FIREPOWER_CATEGORIES: frozenset[EquipmentCategory] = frozenset({
    EquipmentCategory.PROPULSION,
    EquipmentCategory.WEAPON,
    EquipmentCategory.POWER,
})

_SENSING_C2_CATEGORIES: frozenset[EquipmentCategory] = frozenset({
    EquipmentCategory.SENSOR,
    EquipmentCategory.COMMUNICATION,
    EquipmentCategory.NAVIGATION,
})

_MAINTENANCE_RECORD_KEYS: frozenset[str] = frozenset({
    "unit_id",
    "equipment_id",
    "status",
    "hours_since_maintenance",
    "maintenance_due_hours",
    "repair_start_time",
    "estimated_repair_hours",
    "repair_elapsed",
    "condition",
    "operational",
    "equipment_category",
    "unit_domain",
    "required_spares_item_id",
    "fault_detected_time_hours",
    "priority",
    "reserved_spares_item_id",
    "reserved_spares_qty",
    "consumed_spares_qty",
    "parts_shortage_reported",
    "last_failure_reason",
})

_MAINTENANCE_STATE_KEYS: frozenset[str] = frozenset({
    "schema_version",
    "runtime_owned",
    "sim_time",
    "subsystem_shapes",
    "unit_base_max_speeds",
    "records",
    "suspended_archives",
})


# ---------------------------------------------------------------------------
# Enums, doctrinal mappings, & lifecycle events
# ---------------------------------------------------------------------------


class MaintenanceStatus(enum.IntEnum):
    """Equipment maintenance state (DA PAM 750-8 / AR 700-138)."""

    OPERATIONAL = 0
    MAINTENANCE_DUE = 1
    UNDER_REPAIR = 2
    AWAITING_PARTS = 3
    DEADLINE = 4  # non-operational, awaiting higher-level repair or evacuation


class MaintenancePriority(enum.IntEnum):
    """Doctrinal repair work-order priority (AR 750-1 / FM 4-30.31).

    Lower integer value indicates higher repair urgency.
    """

    DEADLINED_MOBILITY_FIREPOWER = 1  # NMC propulsion, weapon, power
    DEADLINED_SENSING_C2 = 2  # NMC sensor, communication, navigation
    DEADLINED_PROTECTION_UTILITY = 3  # NMC protection, utility
    SCHEDULED_PMCS = 4  # routine MAINTENANCE_DUE preventive service


@dataclass(frozen=True)
class MaintenanceCancelledEvent(Event):
    """Published when an in-progress repair is cancelled before completion."""

    unit_id: str
    equipment_id: str
    reason: str
    spares_item_id: str
    spares_returned: float
    spares_forfeited: float


@dataclass(frozen=True)
class MaintenanceFailedEvent(Event):
    """Published when a repair cannot start or escalates due to parts shortage."""

    unit_id: str
    equipment_id: str
    reason: str
    required_spares_item_id: str
    required_spares_qty: float
    available_spares_qty: float
    reachable_depot_stock: float


def class_ix_item_for_equipment(
    domain: Domain,
    category: EquipmentCategory,
) -> str:
    """Resolve the canonical Class IX spares catalog item for one equipment item.

    Electronics/C4I/sensor/navigation/power items map to
    ``spare_parts_electronics`` across all domains (MIL-HDBK-217F LRU kits).
    Platform mechanical/weapon/hull items map by platform ``Domain`` to
    ``spare_parts_ground``, ``spare_parts_aviation``, or ``spare_parts_naval``
    matching ``data/logistics/supply_items/class_ix.yaml``.
    """
    if not isinstance(domain, Domain):
        raise ValueError(f"Expected Domain enum; got {domain!r}")
    if not isinstance(category, EquipmentCategory):
        raise ValueError(f"Expected EquipmentCategory enum; got {category!r}")
    if category in _ELECTRONICS_CATEGORIES:
        return CLASS_IX_ITEM_ELECTRONICS
    if domain in (Domain.GROUND, Domain.AMPHIBIOUS):
        return CLASS_IX_ITEM_GROUND
    if domain is Domain.AERIAL:
        return CLASS_IX_ITEM_AVIATION
    if domain in (Domain.NAVAL, Domain.SUBMARINE):
        return CLASS_IX_ITEM_NAVAL
    raise ValueError(f"Unsupported domain {domain!r} for Class IX spares mapping")


def maintenance_priority_for(
    status: MaintenanceStatus,
    category: EquipmentCategory | None,
) -> MaintenancePriority:
    """Return doctrinal repair priority for *status* and *category*."""
    if status is MaintenanceStatus.MAINTENANCE_DUE:
        return MaintenancePriority.SCHEDULED_PMCS
    if category in _MOBILITY_FIREPOWER_CATEGORIES:
        return MaintenancePriority.DEADLINED_MOBILITY_FIREPOWER
    if category in _SENSING_C2_CATEGORIES:
        return MaintenancePriority.DEADLINED_SENSING_C2
    return MaintenancePriority.DEADLINED_PROTECTION_UTILITY


# ---------------------------------------------------------------------------
# Strict numeric / key validation helpers
# ---------------------------------------------------------------------------


def _require_nonempty_str(value: Any, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty trimmed string; got {value!r}")
    return value


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number; got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number; got {value!r}")
    return number


def _require_nonnegative_float(value: Any, label: str) -> float:
    number = _require_finite_float(value, label)
    if number < 0.0:
        raise ValueError(f"{label} must be non-negative; got {number!r}")
    return number


def _require_positive_float(value: Any, label: str) -> float:
    number = _require_finite_float(value, label)
    if number <= 0.0:
        raise ValueError(f"{label} must be positive; got {number!r}")
    return number


def _require_unit_interval(value: Any, label: str) -> float:
    number = _require_finite_float(value, label)
    if not 0.0 <= number <= 1.0:
        raise ValueError(f"{label} must be in [0, 1]; got {number!r}")
    return number


def _require_strict_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict boolean; got {value!r}")
    return value


def _require_strict_enum(
    value: Any,
    enum_cls: type[enum.IntEnum],
    label: str,
) -> Any:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a strict integer enum value; got {value!r}")
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise ValueError(f"{label} has invalid value {value!r}") from exc


def _plan_fingerprint(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _unit_side(unit: Unit) -> str:
    side = unit.side
    return side if isinstance(side, str) else side.value


def _is_aggregate_proxy_unit(unit: Unit) -> bool:
    return type(unit) is Unit and not unit.equipment


# ---------------------------------------------------------------------------
# MaintenanceRecord (single condition / operational authority)
# ---------------------------------------------------------------------------


class MaintenanceRecord:
    """Per-equipment maintenance state bound to one live ``EquipmentItem``.

    When bound to a live ``EquipmentItem`` (the exact instance referenced by
    ``Unit.equipment``, ``WeaponInstance.equipment``, and
    ``SensorInstance.equipment``), reading or setting ``condition`` or
    ``operational`` operates directly on that single live object so condition
    and readiness cannot drift across subsystems.
    """

    def __init__(
        self,
        unit_id: str,
        equipment_id: str,
        status: MaintenanceStatus = MaintenanceStatus.OPERATIONAL,
        hours_since_maintenance: float = 0.0,
        maintenance_due_hours: float = 500.0,
        repair_start_time: float | None = None,
        estimated_repair_hours: float = 0.0,
        repair_elapsed: float = 0.0,
        condition: float = 1.0,
        *,
        operational: bool | None = None,
        equipment_category: EquipmentCategory | None = None,
        unit_domain: Domain | None = None,
        required_spares_item_id: str | None = None,
        fault_detected_time_hours: float | None = None,
        priority: int = int(MaintenancePriority.SCHEDULED_PMCS),
        reserved_spares_item_id: str | None = None,
        reserved_spares_qty: float = 0.0,
        consumed_spares_qty: float = 0.0,
        parts_shortage_reported: bool = False,
        last_failure_reason: str | None = None,
        bound_equipment: EquipmentItem | None = None,
    ) -> None:
        self.unit_id = unit_id
        self.equipment_id = equipment_id
        self.status = status
        self.hours_since_maintenance = float(hours_since_maintenance)
        self.maintenance_due_hours = float(maintenance_due_hours)
        self.repair_start_time = (
            None if repair_start_time is None else float(repair_start_time)
        )
        self.estimated_repair_hours = float(estimated_repair_hours)
        self.repair_elapsed = float(repair_elapsed)
        self.equipment_category = equipment_category
        self.unit_domain = unit_domain
        self.required_spares_item_id = required_spares_item_id
        self.fault_detected_time_hours = (
            None
            if fault_detected_time_hours is None
            else float(fault_detected_time_hours)
        )
        self.priority = int(priority)
        self.reserved_spares_item_id = reserved_spares_item_id
        self.reserved_spares_qty = float(reserved_spares_qty)
        self.consumed_spares_qty = float(consumed_spares_qty)
        self.parts_shortage_reported = bool(parts_shortage_reported)
        self.last_failure_reason = last_failure_reason
        self._bound_equipment: EquipmentItem | None = bound_equipment
        if bound_equipment is not None:
            self._condition = float(bound_equipment.condition)
            self._operational = bool(bound_equipment.operational)
        else:
            self._condition = float(condition)
            if operational is None:
                self._operational = (
                    self.status
                    in (
                        MaintenanceStatus.OPERATIONAL,
                        MaintenanceStatus.MAINTENANCE_DUE,
                    )
                    and self._condition > 0.0
                )
            else:
                self._operational = bool(operational)

    @property
    def bound_equipment(self) -> EquipmentItem | None:
        """Return the live ``EquipmentItem`` authority, or ``None`` if unbound."""
        return self._bound_equipment

    @property
    def condition(self) -> float:
        """Equipment condition in ``[0.0, 1.0]`` from the single authority."""
        if self._bound_equipment is not None:
            return float(self._bound_equipment.condition)
        return float(self._condition)

    @condition.setter
    def condition(self, value: float) -> None:
        validated = _require_unit_interval(value, "maintenance condition")
        self._condition = validated
        if self._bound_equipment is not None:
            self._bound_equipment.condition = validated

    @property
    def operational(self) -> bool:
        """Operational flag from the single live ``EquipmentItem`` authority."""
        if self._bound_equipment is not None:
            return bool(
                self._bound_equipment.operational
                and self._bound_equipment.condition > 0.0
            )
        return bool(
            self._operational
            and self._condition > 0.0
            and self.status
            in (
                MaintenanceStatus.OPERATIONAL,
                MaintenanceStatus.MAINTENANCE_DUE,
            )
        )

    def set_operational_state(
        self,
        *,
        condition: float,
        operational: bool,
    ) -> None:
        """Atomically update condition and operational state on the single authority."""
        validated_condition = _require_unit_interval(
            condition,
            "maintenance condition",
        )
        validated_operational = _require_strict_bool(
            operational,
            "maintenance operational",
        )
        self._condition = validated_condition
        self._operational = validated_operational
        if self._bound_equipment is not None:
            self._bound_equipment.condition = validated_condition
            self._bound_equipment.operational = validated_operational

    def to_state_dict(self) -> dict[str, Any]:
        """Return canonical JSON-safe checkpoint dictionary."""
        return {
            "unit_id": self.unit_id,
            "equipment_id": self.equipment_id,
            "status": int(self.status),
            "hours_since_maintenance": float(self.hours_since_maintenance),
            "maintenance_due_hours": float(self.maintenance_due_hours),
            "repair_start_time": (
                None
                if self.repair_start_time is None
                else float(self.repair_start_time)
            ),
            "estimated_repair_hours": float(self.estimated_repair_hours),
            "repair_elapsed": float(self.repair_elapsed),
            "condition": float(self.condition),
            "operational": bool(self.operational),
            "equipment_category": (
                None
                if self.equipment_category is None
                else int(self.equipment_category)
            ),
            "unit_domain": (
                None if self.unit_domain is None else int(self.unit_domain)
            ),
            "required_spares_item_id": self.required_spares_item_id,
            "fault_detected_time_hours": (
                None
                if self.fault_detected_time_hours is None
                else float(self.fault_detected_time_hours)
            ),
            "priority": int(self.priority),
            "reserved_spares_item_id": self.reserved_spares_item_id,
            "reserved_spares_qty": float(self.reserved_spares_qty),
            "consumed_spares_qty": float(self.consumed_spares_qty),
            "parts_shortage_reported": bool(self.parts_shortage_reported),
            "last_failure_reason": self.last_failure_reason,
        }

    def __repr__(self) -> str:
        return (
            f"MaintenanceRecord(unit_id={self.unit_id!r}, "
            f"equipment_id={self.equipment_id!r}, status={self.status.name}, "
            f"condition={self.condition:.3f}, operational={self.operational})"
        )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class MaintenanceConfig(BaseModel):
    """Tuning parameters for maintenance engine.

    Sources:
    - MIL-HDBK-217F "Reliability Prediction of Electronic Equipment" (1991):
      MTBF 200-1000h for military ground vehicles; 500h is mid-range.
    - MIL-HDBK-472 "Maintainability Prediction": active repair duration
      (``repair_time_hours``, owned by ``EraRuntimeContract``).
    - Temperature thresholds: MIL-STD-810G Method 501.5 / 502.5 — extreme
      heat >45°C and extreme cold <-20°C degrade reliability ~1.5×.
    - Deferred maintenance: FM 4-30.31 "Recovery and Battle Damage
      Assessment" — deferred maintenance doubles failure rate.
    - NMCS deadline thresholds & concurrency: ATP 4-33 / AR 750-1.
    """

    model_config = ConfigDict(frozen=True)

    base_mtbf_hours: float = 500.0
    """Mid-range military vehicle MTBF (MIL-HDBK-217F: 200-1000h)."""
    deferred_maintenance_multiplier: float = 2.0
    """Failure rate multiplier when maintenance overdue (FM 4-30.31)."""
    repair_time_hours: float = 4.0
    """Active repair time in hours (MIL-HDBK-472 / EraRuntimeContract)."""
    spare_parts_per_repair: float = 1.0
    """Class IX repair kits consumed per repair action."""
    environmental_stress_multiplier: float = 1.5
    """Reliability degradation under extreme temperature (MIL-STD-810G)."""
    environmental_stress_threshold_c: float = 45.0
    """Heat stress threshold in °C (MIL-STD-810G Method 501.5)."""
    cold_stress_threshold_c: float = -20.0
    """Cold stress threshold in °C (MIL-STD-810G Method 502.5)."""
    maintenance_due_fraction: float = 0.9
    condition_restored_after_repair: float = 0.95

    use_weibull: bool = False
    """When True, use Weibull hazard function instead of exponential.
    k=1.0 is mathematically identical to exponential (current default).
    Typical military equipment: k=1.2-1.8 (MIL-HDBK-217F, Annex B)."""
    weibull_shape_k: float = 1.0
    """Weibull shape parameter.  k<1: decreasing failure rate (infant
    mortality).  k=1: constant (exponential).  k>1: increasing failure
    rate (wear-out) — typical for mechanical military equipment."""

    auto_repair: bool = True
    """When True in runtime-owned mode, automatically prioritize and start
    repairs from real Class IX inventory in StockpileManager."""
    deadline_condition_threshold: float = 0.0
    """Equipment at or below this condition is diagnosed Non-Mission Capable."""
    parts_wait_deadline_hours: float = 24.0
    """NMCS wait threshold before escalating AWAITING_PARTS to DEADLINE (ATP 4-33)."""
    max_concurrent_repairs_per_unit: int = 1
    """Maximum simultaneous active repairs per unit (organic maintainer bays)."""

    @model_validator(mode="after")
    def _validate_parameters(self) -> MaintenanceConfig:
        _require_positive_float(self.base_mtbf_hours, "base_mtbf_hours")
        mult = _require_finite_float(
            self.deferred_maintenance_multiplier,
            "deferred_maintenance_multiplier",
        )
        if mult < 1.0:
            raise ValueError("deferred_maintenance_multiplier must be >= 1.0")
        _require_positive_float(self.repair_time_hours, "repair_time_hours")
        _require_positive_float(
            self.spare_parts_per_repair,
            "spare_parts_per_repair",
        )
        env_mult = _require_finite_float(
            self.environmental_stress_multiplier,
            "environmental_stress_multiplier",
        )
        if env_mult < 1.0:
            raise ValueError("environmental_stress_multiplier must be >= 1.0")
        hot = _require_finite_float(
            self.environmental_stress_threshold_c,
            "environmental_stress_threshold_c",
        )
        cold = _require_finite_float(
            self.cold_stress_threshold_c,
            "cold_stress_threshold_c",
        )
        if cold >= hot:
            raise ValueError(
                "cold_stress_threshold_c must be < environmental_stress_threshold_c",
            )
        due = _require_finite_float(
            self.maintenance_due_fraction,
            "maintenance_due_fraction",
        )
        if not 0.0 < due <= 1.0:
            raise ValueError("maintenance_due_fraction must be in (0, 1]")
        restored = _require_finite_float(
            self.condition_restored_after_repair,
            "condition_restored_after_repair",
        )
        if not 0.0 < restored <= 1.0:
            raise ValueError("condition_restored_after_repair must be in (0, 1]")
        deadline = _require_finite_float(
            self.deadline_condition_threshold,
            "deadline_condition_threshold",
        )
        if not 0.0 <= deadline < 1.0:
            raise ValueError("deadline_condition_threshold must be in [0, 1)")
        if restored <= deadline:
            raise ValueError(
                "condition_restored_after_repair must exceed "
                "deadline_condition_threshold",
            )
        _require_positive_float(self.weibull_shape_k, "weibull_shape_k")
        _require_positive_float(
            self.parts_wait_deadline_hours,
            "parts_wait_deadline_hours",
        )
        if (
            isinstance(self.max_concurrent_repairs_per_unit, bool)
            or not isinstance(self.max_concurrent_repairs_per_unit, int)
            or self.max_concurrent_repairs_per_unit < 1
        ):
            raise ValueError(
                "max_concurrent_repairs_per_unit must be a positive integer",
            )
        return self


# ---------------------------------------------------------------------------
# Atomic registration & checkpoint plans
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _StagedUnitRegistration:
    unit: Unit
    base_max_speed: float
    records: tuple[MaintenanceRecord, ...]


@dataclass(frozen=True)
class MaintenanceRegistrationPlan:
    """Validated, non-mutating registration batch for runtime units."""

    entries: tuple[_StagedUnitRegistration, ...]
    owner_token: object
    fingerprint: str


@dataclass(frozen=True)
class MaintenanceRestorePlan:
    """Validated, owner-bound atomic checkpoint commit plan."""

    runtime_owned: bool
    sim_time: float
    subsystem_shapes: dict[str, float]
    unit_base_max_speeds: dict[str, float]
    records: dict[str, dict[str, dict[str, Any]]]
    suspended_archives: dict[str, dict[str, Any]]
    owner_token: object
    fingerprint: str


def _restore_plan_payload(plan: MaintenanceRestorePlan) -> dict[str, Any]:
    return {
        "schema_version": _MAINTENANCE_SCHEMA_VERSION,
        "runtime_owned": plan.runtime_owned,
        "sim_time": plan.sim_time,
        "subsystem_shapes": plan.subsystem_shapes,
        "unit_base_max_speeds": plan.unit_base_max_speeds,
        "records": plan.records,
        "suspended_archives": plan.suspended_archives,
    }


def _registration_fingerprint(
    entries: Sequence[_StagedUnitRegistration],
) -> str:
    return _plan_fingerprint([
        {
            "unit_id": entry.unit.entity_id,
            "base_max_speed": entry.base_max_speed,
            "records": [rec.to_state_dict() for rec in entry.records],
        }
        for entry in entries
    ])


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class MaintenanceEngine:
    """Manage equipment maintenance cycles, single-authority condition, and spares.

    Parameters
    ----------
    event_bus : EventBus
        Publishes ``EquipmentBreakdownEvent``, ``MaintenanceStartedEvent``,
        ``MaintenanceCompletedEvent``, ``MaintenanceCancelledEvent``,
        ``MaintenanceFailedEvent``.
    rng : numpy.random.Generator
        Deterministic PRNG stream (``ModuleId.LOGISTICS``).
    config : MaintenanceConfig | None
        Tuning parameters.
    runtime_owned : bool
        When ``True``, enforces strict automatic registration of live
        runtime-owned loadout equipment, single condition/readiness authority,
        real Class IX logistics transactions (rejecting synthetic equipment or
        literal spare-parts arguments), and full cross-owner v119 checkpoint
        integrity.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: MaintenanceConfig | None = None,
        *,
        runtime_owned: bool = False,
    ) -> None:
        if not isinstance(runtime_owned, bool):
            raise TypeError("runtime_owned must be boolean")
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or MaintenanceConfig()
        self._runtime_owned = runtime_owned
        self._records: dict[str, dict[str, MaintenanceRecord]] = {}
        self._bound_units: dict[str, Unit] = {}
        self._unit_base_max_speeds: dict[str, float] = {}
        self._suspended_archives: dict[
            str,
            dict[str, dict[str, MaintenanceRecord]],
        ] = {}
        self._suspended_unit_base_max_speeds: dict[str, dict[str, float]] = {}
        self._sim_time: float = 0.0
        # Phase 56c: per-subsystem Weibull shapes
        self._subsystem_shapes: dict[str, float] = {}
        self._plan_owner_token = object()

    @property
    def config(self) -> MaintenanceConfig:
        """Return the immutable runtime configuration."""
        return self._config

    @property
    def runtime_owned(self) -> bool:
        """Return whether this engine is bound to live production loadouts."""
        return self._runtime_owned

    @property
    def sim_time(self) -> float:
        """Return logical maintenance clock in hours."""
        return self._sim_time

    def registered_unit_ids(self) -> list[str]:
        """Return active registered unit IDs in deterministic sorted order."""
        return sorted(self._records)

    def suspended_aggregate_ids(self) -> list[str]:
        """Return active aggregate IDs holding suspended constituent archives."""
        return sorted(self._suspended_archives)

    def has_record(self, unit_id: str, equipment_id: str) -> bool:
        """Return whether an active record exists for *(unit_id, equipment_id)*."""
        unit_records = self._records.get(unit_id)
        return unit_records is not None and equipment_id in unit_records

    def set_subsystem_shapes(self, shapes: dict[str, float]) -> None:
        """Set per-subsystem Weibull shape parameters.

        Keys are subsystem categories (e.g. ``"engine"``, ``"transmission"``,
        ``"electronics"``).  Equipment IDs are categorized by prefix.
        """
        validated: dict[str, float] = {}
        for category, shape in sorted(shapes.items()):
            _require_nonempty_str(category, "subsystem Weibull category")
            validated[category] = _require_positive_float(
                shape,
                f"subsystem Weibull shape for {category!r}",
            )
        self._subsystem_shapes = validated

    def _get_subsystem_shape(self, rec: MaintenanceRecord | str) -> float:
        """Return Weibull shape k for an equipment record or equipment_id string."""
        if not self._subsystem_shapes:
            return self._config.weibull_shape_k
        if isinstance(rec, str):
            eq_lower = rec.lower()
            eq_category = None
        else:
            eq_lower = rec.equipment_id.lower()
            eq_category = rec.equipment_category
        _PREFIX_MAP = {
            "engine_": "engine",
            "trans_": "transmission",
            "elec_": "electronics",
            "radar_": "electronics",
            "radio_": "electronics",
            "optic_": "optics",
            "track_": "drivetrain",
            "wheel_": "drivetrain",
            "turret_": "turret",
            "weapon_": "weapon",
        }
        for prefix, category in _PREFIX_MAP.items():
            if eq_lower.startswith(prefix):
                return self._subsystem_shapes.get(
                    category,
                    self._config.weibull_shape_k,
                )
        if eq_category is not None:
            _CATEGORY_MAP = {
                EquipmentCategory.PROPULSION: "engine",
                EquipmentCategory.WEAPON: "weapon",
                EquipmentCategory.SENSOR: "electronics",
                EquipmentCategory.COMMUNICATION: "electronics",
                EquipmentCategory.NAVIGATION: "electronics",
                EquipmentCategory.POWER: "electronics",
            }
            mapped = _CATEGORY_MAP.get(eq_category)
            if mapped is not None and mapped in self._subsystem_shapes:
                return self._subsystem_shapes[mapped]
        return self._config.weibull_shape_k

    # -- Automatic runtime-owned loadout registration --

    def prepare_unit_registration(
        self,
        units: Sequence[Unit],
        *,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        unit_sensors: Mapping[str, Sequence[Any]] | None = None,
        mtbf_hours: float | None = None,
        forbidden_unit_ids: frozenset[str] = frozenset(),
    ) -> MaintenanceRegistrationPlan:
        """Validate and stage live loadout equipment records without mutation."""
        if not isinstance(units, Sequence) or isinstance(units, (str, bytes)):
            raise TypeError("units must be a sequence of Unit instances")
        mtbf = (
            self._config.base_mtbf_hours
            if mtbf_hours is None
            else _require_positive_float(mtbf_hours, "mtbf_hours")
        )
        archived_ids = {
            uid
            for archive in self._suspended_archives.values()
            for uid in archive
        }
        existing_ids = (
            set(self._records)
            | set(self._suspended_archives)
            | archived_ids
            | set(forbidden_unit_ids)
        )
        seen_batch_ids: set[str] = set()
        staged_entries: list[_StagedUnitRegistration] = []

        for unit in sorted(units, key=lambda candidate: getattr(candidate, "entity_id", "")):
            if not isinstance(unit, Unit):
                raise TypeError(f"Expected Unit instance; got {type(unit).__name__}")
            uid = _require_nonempty_str(unit.entity_id, "unit entity_id")
            if uid in seen_batch_ids:
                raise ValueError(f"Duplicate maintenance registration unit ID {uid!r}")
            if uid in existing_ids:
                raise ValueError(
                    f"Unit {uid!r} is already registered, archived, or forbidden "
                    "in MaintenanceEngine",
                )
            if _is_aggregate_proxy_unit(unit):
                raise ValueError(
                    f"Aggregate proxy unit {uid!r} cannot be registered for "
                    "equipment maintenance",
                )
            seen_batch_ids.add(uid)
            if not isinstance(unit.domain, Domain):
                raise ValueError(f"Unit {uid!r} has invalid domain {unit.domain!r}")
            base_max_speed = _require_nonnegative_float(
                unit.max_speed,
                f"unit {uid!r} max_speed",
            )

            eq_by_id: dict[str, EquipmentItem] = {}
            unit_records: list[MaintenanceRecord] = []
            for equip in unit.equipment:
                if not isinstance(equip, EquipmentItem):
                    raise TypeError(
                        f"Unit {uid!r} equipment entry must be EquipmentItem",
                    )
                eq_id = _require_nonempty_str(
                    equip.equipment_id,
                    f"unit {uid!r} equipment_id",
                )
                if eq_id in eq_by_id:
                    raise ValueError(
                        f"Unit {uid!r} contains duplicate equipment_id {eq_id!r}",
                    )
                if not isinstance(equip.category, EquipmentCategory):
                    raise ValueError(
                        f"Unit {uid!r}/{eq_id!r} has invalid EquipmentCategory "
                        f"{equip.category!r}",
                    )
                cond = _require_unit_interval(
                    equip.condition,
                    f"unit {uid!r}/{eq_id!r} condition",
                )
                op = _require_strict_bool(
                    equip.operational,
                    f"unit {uid!r}/{eq_id!r} operational",
                )
                spares_item = class_ix_item_for_equipment(
                    unit.domain,
                    equip.category,
                )
                eq_by_id[eq_id] = equip
                is_healthy = op and cond > self._config.deadline_condition_threshold
                status = (
                    MaintenanceStatus.OPERATIONAL
                    if is_healthy
                    else MaintenanceStatus.AWAITING_PARTS
                )
                priority = maintenance_priority_for(status, equip.category)
                record = MaintenanceRecord(
                    unit_id=uid,
                    equipment_id=eq_id,
                    status=status,
                    hours_since_maintenance=0.0,
                    maintenance_due_hours=mtbf * self._config.maintenance_due_fraction,
                    condition=cond,
                    operational=is_healthy,
                    equipment_category=equip.category,
                    unit_domain=unit.domain,
                    required_spares_item_id=spares_item,
                    fault_detected_time_hours=None if is_healthy else self._sim_time,
                    priority=int(priority),
                    bound_equipment=equip,
                )
                unit_records.append(record)

            # Verify live WeaponInstance and SensorInstance links bind to exact
            # EquipmentItem objects owned by this unit.
            if unit_weapons is not None:
                for entry in unit_weapons.get(uid, ()):
                    weapon = entry.weapon if hasattr(entry, "weapon") else entry[0]
                    wpn_eq = getattr(weapon, "equipment", None)
                    if wpn_eq is None or not isinstance(wpn_eq, EquipmentItem):
                        raise ValueError(
                            f"Unit {uid!r} weapon {getattr(weapon, 'weapon_id', '?')!r} "
                            "lacks a bound EquipmentItem",
                        )
                    owned = eq_by_id.get(wpn_eq.equipment_id)
                    if owned is not wpn_eq:
                        raise ValueError(
                            f"Unit {uid!r} weapon {weapon.weapon_id!r} equipment "
                            f"{wpn_eq.equipment_id!r} is detached from Unit.equipment",
                        )
            if unit_sensors is not None:
                for entry in unit_sensors.get(uid, ()):
                    sensor = entry.sensor if hasattr(entry, "sensor") else entry
                    sns_eq = getattr(sensor, "equipment", None)
                    if sns_eq is None or not isinstance(sns_eq, EquipmentItem):
                        raise ValueError(
                            f"Unit {uid!r} sensor {getattr(sensor, 'sensor_id', '?')!r} "
                            "lacks a bound EquipmentItem",
                        )
                    owned = eq_by_id.get(sns_eq.equipment_id)
                    if owned is not sns_eq:
                        raise ValueError(
                            f"Unit {uid!r} sensor {sensor.sensor_id!r} equipment "
                            f"{sns_eq.equipment_id!r} is detached from Unit.equipment",
                        )

            unit_records.sort(key=lambda rec: rec.equipment_id)
            staged_entries.append(
                _StagedUnitRegistration(
                    unit=unit,
                    base_max_speed=base_max_speed,
                    records=tuple(unit_records),
                ),
            )

        prepared = tuple(staged_entries)
        return MaintenanceRegistrationPlan(
            entries=prepared,
            owner_token=self._plan_owner_token,
            fingerprint=_registration_fingerprint(prepared),
        )

    def commit_unit_registration(
        self,
        plan: MaintenanceRegistrationPlan,
    ) -> None:
        """Atomically commit a validated unit registration batch."""
        if not isinstance(plan, MaintenanceRegistrationPlan):
            raise TypeError("plan must be a MaintenanceRegistrationPlan")
        if (
            plan.owner_token is not self._plan_owner_token
            or plan.fingerprint != _registration_fingerprint(plan.entries)
        ):
            raise ValueError(
                "Maintenance registration plan is foreign or was mutated",
            )
        if not plan.entries:
            return
        for entry in plan.entries:
            uid = entry.unit.entity_id
            if uid in self._records or uid in self._suspended_archives:
                raise ValueError(f"Unit {uid!r} is already registered")
        for entry in plan.entries:
            uid = entry.unit.entity_id
            self._bound_units[uid] = entry.unit
            self._unit_base_max_speeds[uid] = entry.base_max_speed
            self._records[uid] = {
                rec.equipment_id: rec for rec in entry.records
            }
            for rec in entry.records:
                if rec.status is MaintenanceStatus.AWAITING_PARTS:
                    rec.set_operational_state(
                        condition=rec.condition,
                        operational=False,
                    )
        self.sync_unit_capabilities()

    def register_runtime_units(
        self,
        units: Sequence[Unit],
        *,
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        unit_sensors: Mapping[str, Sequence[Any]] | None = None,
        mtbf_hours: float | None = None,
    ) -> None:
        """Validate and register live production units and their equipment."""
        plan = self.prepare_unit_registration(
            units,
            unit_weapons=unit_weapons,
            unit_sensors=unit_sensors,
            mtbf_hours=mtbf_hours,
        )
        self.commit_unit_registration(plan)

    def register_equipment(
        self,
        unit_id: str,
        equipment_ids: list[str],
        mtbf_hours: float | None = None,
    ) -> None:
        """Register standalone synthetic equipment items (non-runtime-owned only)."""
        if self._runtime_owned:
            raise ValueError(
                "Runtime-owned MaintenanceEngine rejects synthetic "
                "register_equipment(); register live units via "
                "register_runtime_units()",
            )
        _require_nonempty_str(unit_id, "unit_id")
        if len(equipment_ids) != len(set(equipment_ids)):
            raise ValueError(
                f"Duplicate equipment_id in register_equipment for {unit_id!r}",
            )
        mtbf = (
            self._config.base_mtbf_hours
            if mtbf_hours is None
            else _require_positive_float(mtbf_hours, "mtbf_hours")
        )
        records: dict[str, MaintenanceRecord] = {}
        for eq_id in equipment_ids:
            _require_nonempty_str(eq_id, "equipment_id")
            records[eq_id] = MaintenanceRecord(
                unit_id=unit_id,
                equipment_id=eq_id,
                maintenance_due_hours=mtbf * self._config.maintenance_due_fraction,
            )
        self._records[unit_id] = records
        logger.debug(
            "Registered %d equipment for unit %s (MTBF %.0f hrs)",
            len(equipment_ids),
            unit_id,
            mtbf,
        )

    # -- Diagnosis, breakdown, cancellation, repair, and capability sync --

    def update(
        self,
        dt_hours: float,
        temperature_c: float = 20.0,
        timestamp: datetime | None = None,
    ) -> list[tuple[str, str]]:
        """Advance maintenance timers, diagnose live faults, and roll breakdowns.

        Returns list of ``(unit_id, equipment_id)`` that broke down stochastically.
        """
        dt = _require_nonnegative_float(dt_hours, "dt_hours")
        temp = _require_finite_float(temperature_c, "temperature_c")
        self._sim_time += dt
        breakdowns: list[tuple[str, str]] = []

        for unit_id, records in sorted(self._records.items()):
            live_unit = self._bound_units.get(unit_id)
            if live_unit is not None and live_unit.status in (
                UnitStatus.DESTROYED,
                UnitStatus.SURRENDERED,
            ):
                # Reconcile externally damaged equipment without drawing RNG or
                # advancing operating hours on destroyed/surrendered units.
                for eq_id, rec in sorted(records.items()):
                    bound_eq = rec.bound_equipment
                    if (
                        bound_eq is not None
                        and rec.status
                        in (
                            MaintenanceStatus.OPERATIONAL,
                            MaintenanceStatus.MAINTENANCE_DUE,
                        )
                        and (
                            not bound_eq.operational
                            or bound_eq.condition
                            <= self._config.deadline_condition_threshold
                        )
                    ):
                        rec.status = MaintenanceStatus.DEADLINE
                        rec.set_operational_state(
                            condition=bound_eq.condition,
                            operational=False,
                        )
                continue

            for eq_id, rec in sorted(records.items()):
                if rec.status in (
                    MaintenanceStatus.UNDER_REPAIR,
                    MaintenanceStatus.AWAITING_PARTS,
                    MaintenanceStatus.DEADLINE,
                ):
                    continue

                # Diagnose externally induced battle/attrition faults on the
                # single live EquipmentItem without consuming RNG.
                bound_eq = rec.bound_equipment
                if bound_eq is not None and (
                    not bound_eq.operational
                    or bound_eq.condition <= self._config.deadline_condition_threshold
                ):
                    rec.status = MaintenanceStatus.AWAITING_PARTS
                    rec.set_operational_state(
                        condition=bound_eq.condition,
                        operational=False,
                    )
                    rec.fault_detected_time_hours = self._sim_time
                    rec.priority = int(
                        maintenance_priority_for(rec.status, rec.equipment_category),
                    )
                    rec.parts_shortage_reported = False
                    rec.last_failure_reason = None
                    continue

                # Accumulate operating hours
                rec.hours_since_maintenance += dt

                # Check if scheduled PMCS maintenance is due
                if (
                    rec.status == MaintenanceStatus.OPERATIONAL
                    and rec.hours_since_maintenance >= rec.maintenance_due_hours
                ):
                    rec.status = MaintenanceStatus.MAINTENANCE_DUE
                    rec.priority = int(MaintenancePriority.SCHEDULED_PMCS)
                    if rec.fault_detected_time_hours is None:
                        rec.fault_detected_time_hours = self._sim_time

                # Compute effective MTBF
                mtbf = self._config.base_mtbf_hours
                if rec.status == MaintenanceStatus.MAINTENANCE_DUE:
                    mtbf /= self._config.deferred_maintenance_multiplier

                # Environmental stress (MIL-STD-810G Methods 501.5 / 502.5)
                if (
                    temp >= self._config.environmental_stress_threshold_c
                    or temp <= self._config.cold_stress_threshold_c
                ):
                    mtbf /= self._config.environmental_stress_multiplier

                # Breakdown check: exponential or Weibull
                if mtbf > 0.0 and dt > 0.0:
                    k = self._get_subsystem_shape(rec)
                    if self._config.use_weibull and k != 1.0:
                        t = max(rec.hours_since_maintenance, dt)
                        eta = mtbf
                        hazard = (k / eta) * (t / eta) ** (k - 1.0)
                        p_fail = 1.0 - math.exp(-hazard * dt)
                    else:
                        p_fail = 1.0 - math.exp(-dt / mtbf)
                    if self._rng.random() < p_fail:
                        rec.status = MaintenanceStatus.AWAITING_PARTS
                        rec.set_operational_state(
                            condition=0.0,
                            operational=False,
                        )
                        rec.fault_detected_time_hours = self._sim_time
                        rec.priority = int(
                            maintenance_priority_for(
                                rec.status,
                                rec.equipment_category,
                            ),
                        )
                        rec.parts_shortage_reported = False
                        rec.last_failure_reason = None
                        breakdowns.append((unit_id, eq_id))
                        if timestamp is not None:
                            self._event_bus.publish(
                                EquipmentBreakdownEvent(
                                    timestamp=timestamp,
                                    source=ModuleId.LOGISTICS,
                                    unit_id=unit_id,
                                    equipment_id=eq_id,
                                ),
                            )
                        logger.info(
                            "Equipment %s/%s broke down (MTBF=%.0f, P=%.4f)",
                            unit_id,
                            eq_id,
                            mtbf,
                            p_fail,
                        )

        return breakdowns

    def start_repair(
        self,
        unit_id: str,
        equipment_id: str,
        spare_parts_available: float = 0.0,
        timestamp: datetime | None = None,
    ) -> bool:
        """Start repair using a caller-supplied parts count (standalone only).

        Runtime-owned production engines reject this literal-parts entrypoint;
        production repairs must route through ``start_repair_from_logistics()``
        backed by ``StockpileManager`` / ``LogisticsRuntime`` Class IX inventory.
        """
        if self._runtime_owned:
            raise ValueError(
                "Runtime-owned MaintenanceEngine rejects literal "
                "spare_parts_available; route repairs through "
                "start_repair_from_logistics() and StockpileManager Class IX",
            )
        rec = self._records[unit_id][equipment_id]
        if rec.status not in (
            MaintenanceStatus.AWAITING_PARTS,
            MaintenanceStatus.MAINTENANCE_DUE,
        ):
            return False

        if spare_parts_available < self._config.spare_parts_per_repair:
            return False

        rec.status = MaintenanceStatus.UNDER_REPAIR
        rec.repair_start_time = self._sim_time
        rec.estimated_repair_hours = self._config.repair_time_hours
        rec.repair_elapsed = 0.0
        rec.set_operational_state(condition=rec.condition, operational=False)

        if timestamp is not None:
            self._event_bus.publish(
                MaintenanceStartedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=unit_id,
                    equipment_id=equipment_id,
                    estimated_hours=rec.estimated_repair_hours,
                ),
            )
        return True

    def start_repair_from_logistics(
        self,
        unit_id: str,
        equipment_id: str,
        *,
        stockpile_manager: Any,
        logistics_runtime: Any = None,
        enable_supply_network: bool = True,
        timestamp: datetime | None = None,
    ) -> bool:
        """Start repair by reserving real catalog Class IX spares from logistics.

        Returns ``True`` when the full Class IX kit requirement was atomically
        reserved from ``StockpileManager`` and repair entered ``UNDER_REPAIR``.
        On parts shortage, publishes ``MaintenanceFailedEvent`` once per
        shortage episode and returns ``False`` without mutating inventory.
        """
        if stockpile_manager is None:
            raise ValueError(
                "Class IX repair requires a StockpileManager owner",
            )
        rec = self._records[unit_id][equipment_id]
        if rec.status not in (
            MaintenanceStatus.AWAITING_PARTS,
            MaintenanceStatus.DEADLINE,
            MaintenanceStatus.MAINTENANCE_DUE,
        ):
            return False
        live_unit = self._bound_units.get(unit_id)
        if live_unit is not None and live_unit.status is not UnitStatus.ACTIVE:
            return False

        item_id = rec.required_spares_item_id
        if item_id is None or item_id not in CANONICAL_CLASS_IX_ITEMS:
            raise ValueError(
                f"Maintenance record {unit_id!r}/{equipment_id!r} lacks a "
                f"canonical Class IX spares mapping ({item_id!r})",
            )
        required_qty = self._config.spare_parts_per_repair
        side = _unit_side(live_unit) if live_unit is not None else ""

        if logistics_runtime is not None and side:
            availability = logistics_runtime.class_ix_reachability(
                unit_id,
                side=side,
                item_id=item_id,
                enable_supply_network=enable_supply_network,
            )
            unit_on_hand = availability.unit_on_hand
            unit_has_capacity = availability.unit_has_capacity
            reachable_depot_stock = availability.reachable_depot_stock
        else:
            unit_on_hand = stockpile_manager.get_unit_spares_available(
                unit_id,
                item_id,
            )
            unit_has_capacity = stockpile_manager.has_unit_spares_supplies(
                unit_id,
                item_id,
            )
            reachable_depot_stock = 0.0

        if unit_on_hand + 1e-12 >= required_qty:
            reserved = stockpile_manager.reserve_unit_spares(
                unit_id,
                item_id,
                required_qty,
                timestamp=timestamp,
            )
            if reserved:
                rec.status = MaintenanceStatus.UNDER_REPAIR
                rec.reserved_spares_item_id = item_id
                rec.reserved_spares_qty = required_qty
                rec.repair_start_time = self._sim_time
                rec.estimated_repair_hours = self._config.repair_time_hours
                rec.repair_elapsed = 0.0
                rec.parts_shortage_reported = False
                rec.last_failure_reason = None
                rec.set_operational_state(
                    condition=rec.condition,
                    operational=False,
                )
                if timestamp is not None:
                    self._event_bus.publish(
                        MaintenanceStartedEvent(
                            timestamp=timestamp,
                            source=ModuleId.LOGISTICS,
                            unit_id=unit_id,
                            equipment_id=equipment_id,
                            estimated_hours=rec.estimated_repair_hours,
                        ),
                    )
                return True

        # Parts unavailable — classify exact logistics failure reason.
        if reachable_depot_stock + 1e-12 >= required_qty:
            reason = "awaiting_depot_resupply"
        elif unit_has_capacity or reachable_depot_stock > 0.0:
            reason = "insufficient_class_ix_spares"
        else:
            reason = "no_reachable_class_ix_supply"
        rec.last_failure_reason = reason
        if not rec.parts_shortage_reported:
            rec.parts_shortage_reported = True
            if timestamp is not None:
                self._event_bus.publish(
                    MaintenanceFailedEvent(
                        timestamp=timestamp,
                        source=ModuleId.LOGISTICS,
                        unit_id=unit_id,
                        equipment_id=equipment_id,
                        reason=reason,
                        required_spares_item_id=item_id,
                        required_spares_qty=required_qty,
                        available_spares_qty=unit_on_hand,
                        reachable_depot_stock=reachable_depot_stock,
                    ),
                )
        return False

    def cancel_repair(
        self,
        unit_id: str,
        equipment_id: str,
        *,
        reason: str = "manual_cancel",
        stockpile_manager: Any = None,
        return_unused_parts: bool = True,
        escalate_to_deadline: bool = False,
        timestamp: datetime | None = None,
    ) -> bool:
        """Cancel an active ``UNDER_REPAIR`` work order and reconcile Class IX escrow."""
        _require_nonempty_str(reason, "cancellation reason")
        rec = self._records[unit_id][equipment_id]
        if rec.status is not MaintenanceStatus.UNDER_REPAIR:
            return False

        spares_item = rec.reserved_spares_item_id or rec.required_spares_item_id or ""
        reserved_qty = rec.reserved_spares_qty
        spares_returned = 0.0
        spares_forfeited = 0.0
        if reserved_qty > 0.0:
            if (
                return_unused_parts
                and stockpile_manager is not None
                and spares_item
            ):
                spares_returned = stockpile_manager.return_unit_spares(
                    unit_id,
                    spares_item,
                    reserved_qty,
                )
            spares_forfeited = max(0.0, reserved_qty - spares_returned)

        rec.reserved_spares_item_id = None
        rec.reserved_spares_qty = 0.0
        rec.repair_start_time = None
        rec.estimated_repair_hours = 0.0
        rec.repair_elapsed = 0.0
        rec.parts_shortage_reported = False
        rec.last_failure_reason = reason

        if escalate_to_deadline:
            rec.status = MaintenanceStatus.DEADLINE
            rec.set_operational_state(
                condition=rec.condition,
                operational=False,
            )
        elif rec.condition > self._config.deadline_condition_threshold:
            # Cancelled preventive PMCS on an intact item returns it to
            # MAINTENANCE_DUE operational service.
            rec.status = MaintenanceStatus.MAINTENANCE_DUE
            rec.set_operational_state(
                condition=rec.condition,
                operational=True,
            )
            rec.priority = int(MaintenancePriority.SCHEDULED_PMCS)
        else:
            rec.status = MaintenanceStatus.AWAITING_PARTS
            rec.set_operational_state(
                condition=rec.condition,
                operational=False,
            )
            rec.priority = int(
                maintenance_priority_for(rec.status, rec.equipment_category),
            )
            if rec.fault_detected_time_hours is None:
                rec.fault_detected_time_hours = self._sim_time

        if timestamp is not None:
            self._event_bus.publish(
                MaintenanceCancelledEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=unit_id,
                    equipment_id=equipment_id,
                    reason=reason,
                    spares_item_id=spares_item,
                    spares_returned=spares_returned,
                    spares_forfeited=spares_forfeited,
                ),
            )
        return True

    def reconcile_unit_interruptions(
        self,
        *,
        stockpile_manager: Any = None,
        timestamp: datetime | None = None,
    ) -> list[tuple[str, str]]:
        """Cancel active repairs interrupted by unit destruction, surrender, or rout."""
        cancelled: list[tuple[str, str]] = []
        for unit_id in sorted(self._records):
            live_unit = self._bound_units.get(unit_id)
            if live_unit is None or live_unit.status is UnitStatus.ACTIVE:
                continue
            if live_unit.status is UnitStatus.DESTROYED:
                reason = "unit_destroyed"
                return_parts = False
                escalate = True
            elif live_unit.status is UnitStatus.SURRENDERED:
                reason = "unit_surrendered"
                return_parts = False
                escalate = True
            elif live_unit.status is UnitStatus.ROUTING:
                reason = "unit_routing"
                return_parts = True
                escalate = False
            else:
                continue
            for eq_id, rec in sorted(self._records[unit_id].items()):
                if rec.status is MaintenanceStatus.UNDER_REPAIR:
                    if self.cancel_repair(
                        unit_id,
                        eq_id,
                        reason=reason,
                        stockpile_manager=stockpile_manager,
                        return_unused_parts=return_parts,
                        escalate_to_deadline=escalate,
                        timestamp=timestamp,
                    ):
                        cancelled.append((unit_id, eq_id))
        return cancelled

    def complete_repairs(
        self,
        dt_hours: float,
        timestamp: datetime | None = None,
    ) -> list[tuple[str, str]]:
        """Advance active repair timers and commit completed repairs."""
        dt = _require_nonnegative_float(dt_hours, "dt_hours")
        completed: list[tuple[str, str]] = []
        for unit_id, records in sorted(self._records.items()):
            for eq_id, rec in sorted(records.items()):
                if rec.status != MaintenanceStatus.UNDER_REPAIR:
                    continue
                rec.repair_elapsed += dt
                if rec.repair_elapsed >= rec.estimated_repair_hours:
                    rec.consumed_spares_qty += rec.reserved_spares_qty
                    rec.reserved_spares_qty = 0.0
                    rec.reserved_spares_item_id = None
                    rec.status = MaintenanceStatus.OPERATIONAL
                    rec.hours_since_maintenance = 0.0
                    rec.fault_detected_time_hours = None
                    rec.parts_shortage_reported = False
                    rec.last_failure_reason = None
                    rec.priority = int(MaintenancePriority.SCHEDULED_PMCS)
                    rec.set_operational_state(
                        condition=self._config.condition_restored_after_repair,
                        operational=True,
                    )
                    completed.append((unit_id, eq_id))
                    if timestamp is not None:
                        self._event_bus.publish(
                            MaintenanceCompletedEvent(
                                timestamp=timestamp,
                                source=ModuleId.LOGISTICS,
                                unit_id=unit_id,
                                equipment_id=eq_id,
                                condition_restored=rec.condition,
                            ),
                        )
                    logger.info("Repair completed: %s/%s", unit_id, eq_id)
        return completed

    def process_automatic_repairs(
        self,
        *,
        stockpile_manager: Any,
        logistics_runtime: Any = None,
        enable_supply_network: bool = True,
        timestamp: datetime | None = None,
    ) -> list[tuple[str, str]]:
        """Prioritize faults, start Class IX repairs, and escalate NMCS deadlines."""
        started: list[tuple[str, str]] = []
        if not self._runtime_owned:
            return started

        # 1. Collect and sort repair candidates by doctrinal priority (AR 750-1 /
        #    FM 4-30.31): (priority, fault_detected_time_hours, unit_id, eq_id).
        active_repairs_by_unit: dict[str, int] = {}
        candidates: list[tuple[int, float, str, str]] = []
        for unit_id, records in sorted(self._records.items()):
            live_unit = self._bound_units.get(unit_id)
            if live_unit is not None and live_unit.status is not UnitStatus.ACTIVE:
                continue
            active_repairs_by_unit[unit_id] = sum(
                1
                for rec in records.values()
                if rec.status is MaintenanceStatus.UNDER_REPAIR
            )
            for eq_id, rec in sorted(records.items()):
                if rec.status in (
                    MaintenanceStatus.AWAITING_PARTS,
                    MaintenanceStatus.DEADLINE,
                    MaintenanceStatus.MAINTENANCE_DUE,
                ):
                    rec.priority = int(
                        maintenance_priority_for(rec.status, rec.equipment_category),
                    )
                    detected_at = (
                        self._sim_time
                        if rec.fault_detected_time_hours is None
                        else rec.fault_detected_time_hours
                    )
                    candidates.append((rec.priority, detected_at, unit_id, eq_id))

        candidates.sort()

        if self._config.auto_repair and stockpile_manager is not None:
            for _priority, _detected_at, unit_id, eq_id in candidates:
                if (
                    active_repairs_by_unit.get(unit_id, 0)
                    >= self._config.max_concurrent_repairs_per_unit
                ):
                    continue
                if self.start_repair_from_logistics(
                    unit_id,
                    eq_id,
                    stockpile_manager=stockpile_manager,
                    logistics_runtime=logistics_runtime,
                    enable_supply_network=enable_supply_network,
                    timestamp=timestamp,
                ):
                    active_repairs_by_unit[unit_id] = (
                        active_repairs_by_unit.get(unit_id, 0) + 1
                    )
                    started.append((unit_id, eq_id))

        # 2. Escalate unrelieved AWAITING_PARTS faults past parts_wait_deadline_hours
        #    to DEADLINE (ATP 4-33 NMC evacuation/deadline threshold).
        for unit_id, records in sorted(self._records.items()):
            live_unit = self._bound_units.get(unit_id)
            if live_unit is not None and live_unit.status is not UnitStatus.ACTIVE:
                continue
            side = _unit_side(live_unit) if live_unit is not None else ""
            for eq_id, rec in sorted(records.items()):
                if rec.status is not MaintenanceStatus.AWAITING_PARTS:
                    continue
                detected_at = (
                    self._sim_time
                    if rec.fault_detected_time_hours is None
                    else rec.fault_detected_time_hours
                )
                if (self._sim_time - detected_at) < self._config.parts_wait_deadline_hours:
                    continue
                rec.status = MaintenanceStatus.DEADLINE
                rec.last_failure_reason = "parts_wait_deadline_exceeded"
                item_id = rec.required_spares_item_id or ""
                available_qty = (
                    stockpile_manager.get_unit_spares_available(unit_id, item_id)
                    if stockpile_manager is not None and item_id
                    else 0.0
                )
                reachable_stock = (
                    logistics_runtime.class_ix_reachability(
                        unit_id,
                        side=side,
                        item_id=item_id,
                        enable_supply_network=enable_supply_network,
                    ).reachable_depot_stock
                    if logistics_runtime is not None and side and item_id
                    else 0.0
                )
                if timestamp is not None:
                    self._event_bus.publish(
                        MaintenanceFailedEvent(
                            timestamp=timestamp,
                            source=ModuleId.LOGISTICS,
                            unit_id=unit_id,
                            equipment_id=eq_id,
                            reason="parts_wait_deadline_exceeded",
                            required_spares_item_id=item_id,
                            required_spares_qty=self._config.spare_parts_per_repair,
                            available_spares_qty=available_qty,
                            reachable_depot_stock=reachable_stock,
                        ),
                    )

        return started

    def sync_unit_capabilities(self) -> None:
        """Project single-authority propulsion readiness onto unit mobility.

        When all ``PROPULSION`` items on a registered unit are non-operational,
        mobility is halted cleanly via ``max_speed = 0.0`` and ``speed = 0.0``
        without falsifying ``UnitStatus.DISABLED`` (preserving depot Class IX
        reachability and automatic recovery when repair completes).
        """
        if not self._runtime_owned:
            return
        for unit_id in sorted(self._records):
            live_unit = self._bound_units.get(unit_id)
            if live_unit is None:
                continue
            propulsion_records = [
                rec
                for rec in self._records[unit_id].values()
                if rec.equipment_category is EquipmentCategory.PROPULSION
            ]
            if not propulsion_records:
                continue
            has_working_propulsion = any(
                rec.status
                in (
                    MaintenanceStatus.OPERATIONAL,
                    MaintenanceStatus.MAINTENANCE_DUE,
                )
                and rec.operational
                for rec in propulsion_records
            )
            if not has_working_propulsion:
                live_unit.max_speed = 0.0
                live_unit.speed = 0.0
            else:
                live_unit.max_speed = self._unit_base_max_speeds[unit_id]

    def get_record(self, unit_id: str, equipment_id: str) -> MaintenanceRecord:
        """Return a maintenance record; raises ``KeyError`` if not found."""
        return self._records[unit_id][equipment_id]

    def get_unit_readiness(self, unit_id: str) -> float:
        """Return fraction of equipment operational (0-1) from single authority."""
        records = self._records.get(unit_id)
        if not records:
            return 1.0
        operational = sum(
            1
            for rec in records.values()
            if rec.status
            in (
                MaintenanceStatus.OPERATIONAL,
                MaintenanceStatus.MAINTENANCE_DUE,
            )
            and rec.operational
        )
        return operational / len(records)

    # -- Live binding validation --

    def validate_live_bindings(
        self,
        *,
        units: Mapping[str, Unit],
        unit_weapons: Mapping[str, Sequence[Any]] | None = None,
        unit_sensors: Mapping[str, Sequence[Any]] | None = None,
        aggregate_constituents: Mapping[str, Sequence[str]] | None = None,
        archived_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]] | None
        ) = None,
        stockpile_state: Mapping[str, Any] | None = None,
    ) -> None:
        """Fail closed if live runtime bindings diverge from MaintenanceEngine."""
        if not self._runtime_owned:
            return
        agg_ids = set(aggregate_constituents or {})
        concrete_units = {
            uid: unit
            for uid, unit in units.items()
            if uid not in agg_ids
        }
        if set(self._records) != set(concrete_units):
            raise ValueError(
                "MaintenanceEngine unit topology disagrees with live roster: "
                f"missing={sorted(set(concrete_units) - set(self._records))!r}, "
                f"extra={sorted(set(self._records) - set(concrete_units))!r}",
            )
        if set(self._suspended_archives) != agg_ids:
            raise ValueError(
                "MaintenanceEngine suspended archives disagree with active aggregates",
            )
        for uid in sorted(concrete_units):
            unit = concrete_units[uid]
            if self._bound_units.get(uid) is not unit:
                raise ValueError(
                    f"MaintenanceEngine bound unit identity diverged for {uid!r}",
                )
            eq_by_id = {eq.equipment_id: eq for eq in unit.equipment}
            if len(eq_by_id) != len(unit.equipment):
                raise ValueError(f"Live unit {uid!r} has duplicate equipment IDs")
            records = self._records[uid]
            if set(records) != set(eq_by_id):
                raise ValueError(
                    f"MaintenanceEngine equipment topology for {uid!r} disagrees "
                    "with Unit.equipment",
                )
            for eq_id, rec in sorted(records.items()):
                if rec.bound_equipment is not eq_by_id[eq_id]:
                    raise ValueError(
                        f"MaintenanceEngine record {uid!r}/{eq_id!r} is detached "
                        "from its live EquipmentItem",
                    )
            if unit_weapons is not None:
                for entry in unit_weapons.get(uid, ()):
                    weapon = entry.weapon if hasattr(entry, "weapon") else entry[0]
                    wpn_eq = getattr(weapon, "equipment", None)
                    if wpn_eq is None or wpn_eq is not eq_by_id.get(wpn_eq.equipment_id):
                        raise ValueError(
                            f"Live weapon on {uid!r} is detached from MaintenanceEngine "
                            "EquipmentItem authority",
                        )
            if unit_sensors is not None:
                for entry in unit_sensors.get(uid, ()):
                    sensor = entry.sensor if hasattr(entry, "sensor") else entry
                    sns_eq = getattr(sensor, "equipment", None)
                    if sns_eq is None or sns_eq is not eq_by_id.get(sns_eq.equipment_id):
                        raise ValueError(
                            f"Live sensor on {uid!r} is detached from MaintenanceEngine "
                            "EquipmentItem authority",
                        )
        # Re-stage the captured snapshot to verify every serialized invariant
        # (including propulsion mobility and Class IX reservation consistency).
        expected_eq = {
            uid: {eq.equipment_id: eq.get_state() for eq in unit.equipment}
            for uid, unit in concrete_units.items()
        }
        expected_wpns = (
            {
                uid: tuple(
                    (
                        entry,
                        (entry.weapon if hasattr(entry, "weapon") else entry[0]).get_state(),
                    )
                    for entry in unit_weapons.get(uid, ())
                )
                for uid in concrete_units
            }
            if unit_weapons is not None
            else None
        )
        expected_sns = (
            {
                uid: tuple(
                    (
                        entry,
                        (entry.sensor if hasattr(entry, "sensor") else entry).get_state(),
                    )
                    for entry in unit_sensors.get(uid, ())
                )
                for uid in concrete_units
            }
            if unit_sensors is not None
            else None
        )
        self.stage_state(
            self.get_state(),
            expected_units=units,
            expected_equipment_states=expected_eq,
            expected_weapon_states=expected_wpns,
            expected_sensor_states=expected_sns,
            expected_stockpile_state=stockpile_state,
            expected_aggregate_constituents=aggregate_constituents,
            expected_archived_equipment_states=archived_equipment_states,
        )

    # -- TYPED_ATOMIC checkpoint protocol --

    @staticmethod
    def _validate_record_keys(
        uid: Any,
        eq_id: Any,
        record: MaintenanceRecord,
    ) -> None:
        for field_name, key, stored in (
            ("unit_id", uid, record.unit_id),
            ("equipment_id", eq_id, record.equipment_id),
        ):
            if (
                type(key) is not str
                or type(stored) is not str
                or not key
                or key != key.strip()
                or key != stored
            ):
                raise ValueError(
                    f"Maintenance record {field_name} must match its string key: "
                    f"{stored!r} under {key!r}",
                )

    def get_state(self) -> dict[str, Any]:
        """Serialize complete canonical maintenance state for v119 checkpoint."""
        records_state: dict[str, dict[str, dict[str, Any]]] = {}
        for uid, records in sorted(self._records.items()):
            unit_state: dict[str, dict[str, Any]] = {}
            for eq_id, rec in sorted(records.items()):
                self._validate_record_keys(uid, eq_id, rec)
                unit_state[eq_id] = rec.to_state_dict()
            records_state[uid] = unit_state

        archives_state: dict[str, dict[str, Any]] = {}
        for agg_id, constituent_map in sorted(self._suspended_archives.items()):
            arch_records: dict[str, dict[str, dict[str, Any]]] = {}
            for uid, records in sorted(constituent_map.items()):
                unit_state = {}
                for eq_id, rec in sorted(records.items()):
                    self._validate_record_keys(uid, eq_id, rec)
                    unit_state[eq_id] = rec.to_state_dict()
                arch_records[uid] = unit_state
            arch_speeds = {
                uid: float(spd)
                for uid, spd in sorted(
                    self._suspended_unit_base_max_speeds.get(agg_id, {}).items(),
                )
            }
            archives_state[agg_id] = {
                "records": arch_records,
                "unit_base_max_speeds": arch_speeds,
            }

        return {
            "schema_version": _MAINTENANCE_SCHEMA_VERSION,
            "runtime_owned": self._runtime_owned,
            "sim_time": float(self._sim_time),
            "subsystem_shapes": {
                k: float(v) for k, v in sorted(self._subsystem_shapes.items())
            },
            "unit_base_max_speeds": {
                uid: float(spd)
                for uid, spd in sorted(self._unit_base_max_speeds.items())
            },
            "records": records_state,
            "suspended_archives": archives_state,
        }

    def _validate_and_normalize_record_dict(
        self,
        uid: Any,
        eq_id: Any,
        raw: Any,
        *,
        sim_time: float,
        runtime_owned: bool,
        legacy_record: bool,
    ) -> dict[str, Any]:
        if type(uid) is not str or not uid or uid != uid.strip():
            raise ValueError(
                f"Maintenance record unit_id must be a non-empty string key: {uid!r}",
            )
        if type(eq_id) is not str or not eq_id or eq_id != eq_id.strip():
            raise ValueError(
                f"Maintenance record equipment_id must be a non-empty string key: {eq_id!r}",
            )
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"Maintenance record {uid!r}/{eq_id!r} must be a mapping",
            )
        for required_key in ("unit_id", "equipment_id"):
            if required_key not in raw:
                raise KeyError(required_key)
        if not legacy_record:
            actual_keys = set(raw)
            if actual_keys != _MAINTENANCE_RECORD_KEYS:
                missing = sorted(_MAINTENANCE_RECORD_KEYS - actual_keys)
                extra = sorted(actual_keys - _MAINTENANCE_RECORD_KEYS)
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} key topology differs: "
                    f"missing={missing!r}, extra={extra!r}",
                )
        stored_uid = raw["unit_id"]
        stored_eq = raw["equipment_id"]
        if type(stored_uid) is not str or stored_uid != uid:
            raise ValueError(
                f"Maintenance record unit_id must match its string key: "
                f"{stored_uid!r} under {uid!r}",
            )
        if type(stored_eq) is not str or stored_eq != eq_id:
            raise ValueError(
                f"Maintenance record equipment_id must match its string key: "
                f"{stored_eq!r} under {eq_id!r}",
            )

        status = _require_strict_enum(
            raw["status"],
            MaintenanceStatus,
            f"maintenance record {uid!r}/{eq_id!r} status",
        )
        hours_since = _require_nonnegative_float(
            raw["hours_since_maintenance"],
            f"maintenance record {uid!r}/{eq_id!r} hours_since_maintenance",
        )
        due_hours = _require_positive_float(
            raw["maintenance_due_hours"],
            f"maintenance record {uid!r}/{eq_id!r} maintenance_due_hours",
        )
        raw_repair_start = raw.get("repair_start_time")
        repair_start = (
            None
            if raw_repair_start is None
            else _require_nonnegative_float(
                raw_repair_start,
                f"maintenance record {uid!r}/{eq_id!r} repair_start_time",
            )
        )
        est_repair = _require_nonnegative_float(
            raw["estimated_repair_hours"],
            f"maintenance record {uid!r}/{eq_id!r} estimated_repair_hours",
        )
        repair_elapsed = _require_nonnegative_float(
            raw.get("repair_elapsed", 0.0),
            f"maintenance record {uid!r}/{eq_id!r} repair_elapsed",
        )
        condition = _require_unit_interval(
            raw["condition"],
            f"maintenance record {uid!r}/{eq_id!r} condition",
        )

        if legacy_record:
            operational = (
                status
                in (
                    MaintenanceStatus.OPERATIONAL,
                    MaintenanceStatus.MAINTENANCE_DUE,
                )
                and condition > self._config.deadline_condition_threshold
            )
            eq_cat = None
            unit_dom = None
            req_spares = None
            fault_time = None
            priority = int(maintenance_priority_for(status, None))
            res_item = None
            res_qty = 0.0
            cons_qty = 0.0
            shortage_reported = False
            last_failure = None
        else:
            operational = _require_strict_bool(
                raw["operational"],
                f"maintenance record {uid!r}/{eq_id!r} operational",
            )
            raw_cat = raw["equipment_category"]
            eq_cat = (
                None
                if raw_cat is None
                else int(
                    _require_strict_enum(
                        raw_cat,
                        EquipmentCategory,
                        f"maintenance record {uid!r}/{eq_id!r} equipment_category",
                    ),
                )
            )
            raw_dom = raw["unit_domain"]
            unit_dom = (
                None
                if raw_dom is None
                else int(
                    _require_strict_enum(
                        raw_dom,
                        Domain,
                        f"maintenance record {uid!r}/{eq_id!r} unit_domain",
                    ),
                )
            )
            req_spares = raw["required_spares_item_id"]
            if req_spares is not None:
                _require_nonempty_str(
                    req_spares,
                    f"maintenance record {uid!r}/{eq_id!r} required_spares_item_id",
                )
                if req_spares not in CANONICAL_CLASS_IX_ITEMS:
                    raise ValueError(
                        f"Maintenance record {uid!r}/{eq_id!r} has unknown "
                        f"Class IX item {req_spares!r}",
                    )
            raw_fault = raw["fault_detected_time_hours"]
            fault_time = (
                None
                if raw_fault is None
                else _require_nonnegative_float(
                    raw_fault,
                    f"maintenance record {uid!r}/{eq_id!r} fault_detected_time_hours",
                )
            )
            priority = int(
                _require_strict_enum(
                    raw["priority"],
                    MaintenancePriority,
                    f"maintenance record {uid!r}/{eq_id!r} priority",
                ),
            )
            res_item = raw["reserved_spares_item_id"]
            if res_item is not None:
                _require_nonempty_str(
                    res_item,
                    f"maintenance record {uid!r}/{eq_id!r} reserved_spares_item_id",
                )
                if res_item not in CANONICAL_CLASS_IX_ITEMS:
                    raise ValueError(
                        f"Maintenance record {uid!r}/{eq_id!r} reserved unknown "
                        f"Class IX item {res_item!r}",
                    )
            res_qty = _require_nonnegative_float(
                raw["reserved_spares_qty"],
                f"maintenance record {uid!r}/{eq_id!r} reserved_spares_qty",
            )
            cons_qty = _require_nonnegative_float(
                raw["consumed_spares_qty"],
                f"maintenance record {uid!r}/{eq_id!r} consumed_spares_qty",
            )
            shortage_reported = _require_strict_bool(
                raw["parts_shortage_reported"],
                f"maintenance record {uid!r}/{eq_id!r} parts_shortage_reported",
            )
            last_failure = raw["last_failure_reason"]
            if last_failure is not None:
                _require_nonempty_str(
                    last_failure,
                    f"maintenance record {uid!r}/{eq_id!r} last_failure_reason",
                )

        if repair_start is not None and repair_start > sim_time + 1e-9:
            raise ValueError(
                f"Maintenance record {uid!r}/{eq_id!r} repair_start_time "
                f"({repair_start}) exceeds sim_time ({sim_time})",
            )
        if fault_time is not None and fault_time > sim_time + 1e-9:
            raise ValueError(
                f"Maintenance record {uid!r}/{eq_id!r} fault_detected_time_hours "
                f"({fault_time}) exceeds sim_time ({sim_time})",
            )

        # Status vs operational & Class IX reservation invariants.
        if status is MaintenanceStatus.UNDER_REPAIR:
            if operational:
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} UNDER_REPAIR cannot "
                    "be operational",
                )
            if repair_start is None or est_repair <= 0.0:
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} UNDER_REPAIR requires "
                    "repair_start_time and positive estimated_repair_hours",
                )
            if runtime_owned:
                if (
                    res_qty <= 0.0
                    or res_item is None
                    or res_item != req_spares
                    or not math.isclose(
                        res_qty,
                        self._config.spare_parts_per_repair,
                        rel_tol=0.0,
                        abs_tol=1e-9,
                    )
                ):
                    raise ValueError(
                        f"Runtime-owned UNDER_REPAIR record {uid!r}/{eq_id!r} "
                        "requires matching positive Class IX spares reservation",
                    )
        elif status in (
            MaintenanceStatus.AWAITING_PARTS,
            MaintenanceStatus.DEADLINE,
        ):
            if operational:
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} in {status.name} "
                    "cannot be operational",
                )
            if res_qty > 0.0 or res_item is not None:
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} in {status.name} "
                    "cannot hold an active Class IX reservation",
                )
        else:
            # OPERATIONAL or MAINTENANCE_DUE
            if not operational or condition <= self._config.deadline_condition_threshold:
                if not legacy_record or runtime_owned:
                    raise ValueError(
                        f"Maintenance record {uid!r}/{eq_id!r} in {status.name} "
                        "must be operational with condition above deadline threshold",
                    )
            if res_qty > 0.0 or res_item is not None:
                raise ValueError(
                    f"Maintenance record {uid!r}/{eq_id!r} in {status.name} "
                    "cannot hold an active Class IX reservation",
                )

        return {
            "unit_id": uid,
            "equipment_id": eq_id,
            "status": int(status),
            "hours_since_maintenance": hours_since,
            "maintenance_due_hours": due_hours,
            "repair_start_time": repair_start,
            "estimated_repair_hours": est_repair,
            "repair_elapsed": repair_elapsed,
            "condition": condition,
            "operational": operational,
            "equipment_category": eq_cat,
            "unit_domain": unit_dom,
            "required_spares_item_id": req_spares,
            "fault_detected_time_hours": fault_time,
            "priority": priority,
            "reserved_spares_item_id": res_item,
            "reserved_spares_qty": res_qty,
            "consumed_spares_qty": cons_qty,
            "parts_shortage_reported": shortage_reported,
            "last_failure_reason": last_failure,
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Any]]] | None
        ) = None,
        expected_weapon_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_sensor_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_stockpile_state: Mapping[str, Any] | None = None,
        expected_aggregate_constituents: Mapping[str, Sequence[str]] | None = None,
        expected_archived_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]] | None
        ) = None,
        allow_legacy_state: bool = False,
    ) -> MaintenanceRestorePlan:
        """Validate complete maintenance checkpoint state without live mutation."""
        if not isinstance(state, Mapping):
            raise TypeError("Maintenance checkpoint state must be a mapping")
        if not isinstance(allow_legacy_state, bool):
            raise TypeError("allow_legacy_state must be boolean")

        is_legacy_payload = "schema_version" not in state
        if is_legacy_payload:
            if self._runtime_owned or not allow_legacy_state:
                raise ValueError(
                    "Maintenance checkpoint is missing required schema_version",
                )
            extra = set(state) - {"sim_time", "records"}
            if extra or "records" not in state:
                raise ValueError(
                    f"Legacy maintenance state has invalid keys: {sorted(state)!r}",
                )
            sim_time = _require_nonnegative_float(
                state.get("sim_time", 0.0),
                "maintenance sim_time",
            )
            raw_records = state["records"]
            if not isinstance(raw_records, Mapping):
                raise ValueError("Maintenance records must be a mapping")
            staged_records: dict[str, dict[str, dict[str, Any]]] = {}
            for uid, unit_recs in raw_records.items():
                if type(uid) is not str or not uid or uid != uid.strip():
                    raise ValueError(
                        f"Maintenance record unit_id must be a string key: {uid!r}",
                    )
                if not isinstance(unit_recs, Mapping):
                    raise ValueError(
                        f"Maintenance records for {uid!r} must be a mapping",
                    )
                normalized_unit: dict[str, dict[str, Any]] = {}
                for eq_id, raw_rec in unit_recs.items():
                    normalized_unit[eq_id] = self._validate_and_normalize_record_dict(
                        uid,
                        eq_id,
                        raw_rec,
                        sim_time=sim_time,
                        runtime_owned=False,
                        legacy_record=True,
                    )
                staged_records[uid] = {
                    k: normalized_unit[k] for k in sorted(normalized_unit)
                }
            plan = MaintenanceRestorePlan(
                runtime_owned=False,
                sim_time=sim_time,
                subsystem_shapes=dict(self._subsystem_shapes),
                unit_base_max_speeds={},
                records={k: staged_records[k] for k in sorted(staged_records)},
                suspended_archives={},
                owner_token=self._plan_owner_token,
                fingerprint="",
            )
            return replace(
                plan,
                fingerprint=_plan_fingerprint(_restore_plan_payload(plan)),
            )

        # Strict schema v2 validation
        actual_keys = set(state)
        if actual_keys != _MAINTENANCE_STATE_KEYS:
            missing = sorted(_MAINTENANCE_STATE_KEYS - actual_keys)
            extra = sorted(actual_keys - _MAINTENANCE_STATE_KEYS)
            raise ValueError(
                "Maintenance state key topology differs: "
                f"missing={missing!r}, extra={extra!r}",
            )
        schema_version = state["schema_version"]
        if (
            type(schema_version) is not int
            or schema_version != _MAINTENANCE_SCHEMA_VERSION
        ):
            raise ValueError(
                f"Unsupported maintenance schema_version {schema_version!r}; "
                f"expected {_MAINTENANCE_SCHEMA_VERSION}",
            )
        state_runtime_owned = _require_strict_bool(
            state["runtime_owned"],
            "maintenance runtime_owned",
        )
        if state_runtime_owned is not self._runtime_owned:
            raise ValueError(
                "Checkpoint maintenance runtime_owned flag disagrees with target "
                f"runtime (checkpoint={state_runtime_owned}, "
                f"runtime={self._runtime_owned})",
            )
        sim_time = _require_nonnegative_float(
            state["sim_time"],
            "maintenance sim_time",
        )
        raw_shapes = state["subsystem_shapes"]
        if not isinstance(raw_shapes, Mapping):
            raise ValueError("Maintenance subsystem_shapes must be a mapping")
        staged_shapes: dict[str, float] = {}
        for cat, shape_val in raw_shapes.items():
            _require_nonempty_str(cat, "maintenance subsystem shape key")
            staged_shapes[cat] = _require_positive_float(
                shape_val,
                f"maintenance subsystem shape {cat!r}",
            )
        staged_shapes = {k: staged_shapes[k] for k in sorted(staged_shapes)}
        if staged_shapes != {
            k: float(v) for k, v in sorted(self._subsystem_shapes.items())
        }:
            raise ValueError(
                "Checkpoint maintenance subsystem_shapes differ from runtime",
            )

        raw_speeds = state["unit_base_max_speeds"]
        if not isinstance(raw_speeds, Mapping):
            raise ValueError("Maintenance unit_base_max_speeds must be a mapping")
        staged_speeds: dict[str, float] = {}
        for uid, spd in raw_speeds.items():
            _require_nonempty_str(uid, "maintenance unit_base_max_speeds key")
            staged_speeds[uid] = _require_nonnegative_float(
                spd,
                f"maintenance unit_base_max_speeds[{uid!r}]",
            )
        staged_speeds = {k: staged_speeds[k] for k in sorted(staged_speeds)}

        raw_records = state["records"]
        if not isinstance(raw_records, Mapping):
            raise ValueError("Maintenance records must be a mapping")
        staged_records = {}
        for uid, unit_recs in raw_records.items():
            if type(uid) is not str or not uid or uid != uid.strip():
                raise ValueError(
                    f"Maintenance record unit_id must be a string key: {uid!r}",
                )
            if not isinstance(unit_recs, Mapping):
                raise ValueError(
                    f"Maintenance records for {uid!r} must be a mapping",
                )
            normalized_unit = {}
            for eq_id, raw_rec in unit_recs.items():
                normalized_unit[eq_id] = self._validate_and_normalize_record_dict(
                    uid,
                    eq_id,
                    raw_rec,
                    sim_time=sim_time,
                    runtime_owned=state_runtime_owned,
                    legacy_record=False,
                )
            staged_records[uid] = {
                k: normalized_unit[k] for k in sorted(normalized_unit)
            }
        staged_records = {k: staged_records[k] for k in sorted(staged_records)}

        raw_archives = state["suspended_archives"]
        if not isinstance(raw_archives, Mapping):
            raise ValueError("Maintenance suspended_archives must be a mapping")
        staged_archives: dict[str, dict[str, Any]] = {}
        archived_unit_ids: set[str] = set()
        for agg_id, arch_data in raw_archives.items():
            _require_nonempty_str(agg_id, "maintenance suspended archive key")
            if not isinstance(arch_data, Mapping) or set(arch_data) != {
                "records",
                "unit_base_max_speeds",
            }:
                raise ValueError(
                    f"Maintenance suspended archive {agg_id!r} has invalid topology",
                )
            arch_raw_recs = arch_data["records"]
            arch_raw_speeds = arch_data["unit_base_max_speeds"]
            if not isinstance(arch_raw_recs, Mapping) or not isinstance(
                arch_raw_speeds,
                Mapping,
            ):
                raise ValueError(
                    f"Maintenance suspended archive {agg_id!r} records/speeds must be mappings",
                )
            arch_recs: dict[str, dict[str, dict[str, Any]]] = {}
            for uid, unit_recs in arch_raw_recs.items():
                _require_nonempty_str(uid, f"archived maintenance unit {agg_id!r}")
                if uid in staged_records or uid in archived_unit_ids or uid == agg_id:
                    raise ValueError(
                        f"Archived maintenance constituent {uid!r} collides with "
                        "active or archived topology",
                    )
                archived_unit_ids.add(uid)
                if not isinstance(unit_recs, Mapping):
                    raise ValueError(
                        f"Archived maintenance records for {uid!r} must be a mapping",
                    )
                norm_u = {
                    eq_id: self._validate_and_normalize_record_dict(
                        uid,
                        eq_id,
                        raw_rec,
                        sim_time=sim_time,
                        runtime_owned=state_runtime_owned,
                        legacy_record=False,
                    )
                    for eq_id, raw_rec in unit_recs.items()
                }
                arch_recs[uid] = {k: norm_u[k] for k in sorted(norm_u)}
            arch_speeds = {
                _require_nonempty_str(uid, f"archived max_speed key {agg_id!r}"): _require_nonnegative_float(
                    spd,
                    f"archived max_speed {agg_id!r}/{uid!r}",
                )
                for uid, spd in arch_raw_speeds.items()
            }
            if set(arch_speeds) != set(arch_recs):
                raise ValueError(
                    f"Archived maintenance speeds disagree with records for {agg_id!r}",
                )
            staged_archives[agg_id] = {
                "records": {k: arch_recs[k] for k in sorted(arch_recs)},
                "unit_base_max_speeds": {k: arch_speeds[k] for k in sorted(arch_speeds)},
            }
        staged_archives = {k: staged_archives[k] for k in sorted(staged_archives)}

        if state_runtime_owned:
            if set(staged_speeds) != set(staged_records):
                raise ValueError(
                    "Maintenance unit_base_max_speeds topology disagrees with records",
                )
            self._cross_validate_runtime_checkpoint(
                staged_records=staged_records,
                staged_speeds=staged_speeds,
                staged_archives=staged_archives,
                expected_units=expected_units,
                expected_equipment_states=expected_equipment_states,
                expected_weapon_states=expected_weapon_states,
                expected_sensor_states=expected_sensor_states,
                expected_stockpile_state=expected_stockpile_state,
                expected_aggregate_constituents=expected_aggregate_constituents,
                expected_archived_equipment_states=expected_archived_equipment_states,
            )
        elif staged_archives:
            raise ValueError(
                "Non-runtime-owned MaintenanceEngine cannot contain suspended_archives",
            )

        plan = MaintenanceRestorePlan(
            runtime_owned=state_runtime_owned,
            sim_time=sim_time,
            subsystem_shapes=staged_shapes,
            unit_base_max_speeds=staged_speeds,
            records=staged_records,
            suspended_archives=staged_archives,
            owner_token=self._plan_owner_token,
            fingerprint="",
        )
        return replace(
            plan,
            fingerprint=_plan_fingerprint(_restore_plan_payload(plan)),
        )

    def _cross_validate_runtime_checkpoint(
        self,
        *,
        staged_records: Mapping[str, Mapping[str, Mapping[str, Any]]],
        staged_speeds: Mapping[str, float],
        staged_archives: Mapping[str, Mapping[str, Any]],
        expected_units: Mapping[str, Unit] | None,
        expected_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Any]]] | None
        ),
        expected_weapon_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ),
        expected_sensor_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ),
        expected_stockpile_state: Mapping[str, Any] | None,
        expected_aggregate_constituents: Mapping[str, Sequence[str]] | None,
        expected_archived_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]] | None
        ),
    ) -> None:
        """Cross-validate staged runtime-owned maintenance against all live owners."""
        agg_constituents = {
            agg_id: tuple(constituents)
            for agg_id, constituents in sorted(
                (expected_aggregate_constituents or {}).items(),
            )
        }
        agg_ids = set(agg_constituents)
        if set(staged_archives) != agg_ids:
            raise ValueError(
                "Maintenance suspended_archives topology disagrees with "
                f"active aggregates: expected={sorted(agg_ids)!r}, "
                f"actual={sorted(staged_archives)!r}",
            )
        for agg_id, expected_constituents in agg_constituents.items():
            actual_constituents = set(staged_archives[agg_id]["records"])
            if actual_constituents != set(expected_constituents):
                raise ValueError(
                    f"Maintenance archive {agg_id!r} constituents disagree with "
                    f"aggregation state: expected={sorted(expected_constituents)!r}, "
                    f"actual={sorted(actual_constituents)!r}",
                )
            if (
                expected_archived_equipment_states is not None
                and agg_id in expected_archived_equipment_states
            ):
                arch_eq_by_unit = expected_archived_equipment_states[agg_id]
                for uid, unit_recs in sorted(staged_archives[agg_id]["records"].items()):
                    expected_eq_map = arch_eq_by_unit.get(uid)
                    if expected_eq_map is None or set(unit_recs) != set(expected_eq_map):
                        raise ValueError(
                            f"Archived maintenance equipment topology for {agg_id!r}/{uid!r} "
                            "disagrees with constituent snapshot",
                        )
                    for eq_id, rec in sorted(unit_recs.items()):
                        eq_st = expected_eq_map[eq_id]
                        if rec["equipment_category"] != int(eq_st["category"]):
                            raise ValueError(
                                f"Archived maintenance category mismatch for "
                                f"{agg_id!r}/{uid!r}/{eq_id!r}",
                            )
                        if not math.isclose(
                            float(rec["condition"]),
                            float(eq_st["condition"]),
                            rel_tol=0.0,
                            abs_tol=1e-12,
                        ) or bool(rec["operational"]) is not bool(eq_st["operational"]):
                            raise ValueError(
                                f"Archived maintenance condition/operational mismatch "
                                f"for {agg_id!r}/{uid!r}/{eq_id!r}",
                            )

        if expected_units is not None:
            proxy_collisions = sorted(set(staged_records) & agg_ids)
            if proxy_collisions:
                raise ValueError(
                    "Maintenance records cannot target aggregate proxy units: "
                    f"{proxy_collisions!r}",
                )
            concrete_units = {
                uid: unit
                for uid, unit in expected_units.items()
                if uid not in agg_ids
            }
            for uid, unit in concrete_units.items():
                if _is_aggregate_proxy_unit(unit) and uid in staged_records:
                    raise ValueError(
                        f"Maintenance record targets aggregate proxy unit {uid!r}",
                    )
            if set(staged_records) != set(concrete_units):
                raise ValueError(
                    "Checkpoint maintenance unit topology disagrees with roster: "
                    f"missing={sorted(set(concrete_units) - set(staged_records))!r}, "
                    f"extra={sorted(set(staged_records) - set(concrete_units))!r}",
                )
            for uid in sorted(concrete_units):
                unit = concrete_units[uid]
                unit_recs = staged_records[uid]
                if expected_equipment_states is not None:
                    expected_eq_map = expected_equipment_states.get(uid)
                else:
                    expected_eq_map = {
                        eq.equipment_id: eq.get_state() for eq in unit.equipment
                    }
                if expected_eq_map is None:
                    raise ValueError(
                        f"Checkpoint missing unit equipment states for {uid!r}",
                    )
                if set(unit_recs) != set(expected_eq_map):
                    raise ValueError(
                        f"Checkpoint maintenance equipment topology for {uid!r} "
                        "disagrees with Unit.equipment: "
                        f"missing={sorted(set(expected_eq_map) - set(unit_recs))!r}, "
                        f"extra={sorted(set(unit_recs) - set(expected_eq_map))!r}",
                    )

                propulsion_recs: list[Mapping[str, Any]] = []
                active_repairs = 0
                for eq_id, rec in sorted(unit_recs.items()):
                    if int(rec["status"]) == int(MaintenanceStatus.UNDER_REPAIR):
                        active_repairs += 1
                    eq_state = expected_eq_map[eq_id]
                    expected_cat = EquipmentCategory(int(eq_state["category"]))
                    expected_spares = class_ix_item_for_equipment(
                        unit.domain,
                        expected_cat,
                    )
                    if rec["equipment_category"] != int(expected_cat):
                        raise ValueError(
                            f"Checkpoint maintenance category mismatch for "
                            f"{uid!r}/{eq_id!r}",
                        )
                    if rec["unit_domain"] != int(unit.domain):
                        raise ValueError(
                            f"Checkpoint maintenance domain mismatch for "
                            f"{uid!r}/{eq_id!r}",
                        )
                    if rec["required_spares_item_id"] != expected_spares:
                        raise ValueError(
                            f"Checkpoint maintenance Class IX item mismatch for "
                            f"{uid!r}/{eq_id!r}: expected {expected_spares!r}, "
                            f"got {rec['required_spares_item_id']!r}",
                        )
                    eq_cond = _require_unit_interval(
                        eq_state["condition"],
                        f"checkpoint equipment {uid!r}/{eq_id!r} condition",
                    )
                    eq_op = _require_strict_bool(
                        eq_state["operational"],
                        f"checkpoint equipment {uid!r}/{eq_id!r} operational",
                    )
                    if not math.isclose(
                        float(rec["condition"]),
                        eq_cond,
                        rel_tol=0.0,
                        abs_tol=1e-12,
                    ):
                        raise ValueError(
                            f"Split-brain maintenance condition for {uid!r}/{eq_id!r}: "
                            f"maintenance={rec['condition']}, equipment={eq_cond}",
                        )
                    expected_effective_op = eq_op and eq_cond > 0.0
                    if bool(rec["operational"]) is not expected_effective_op:
                        raise ValueError(
                            f"Split-brain maintenance operational flag for "
                            f"{uid!r}/{eq_id!r}: maintenance={rec['operational']}, "
                            f"equipment={expected_effective_op}",
                        )
                    if expected_cat is EquipmentCategory.PROPULSION:
                        propulsion_recs.append(rec)

                # Enforce per-unit repair concurrency cap
                if active_repairs > self._config.max_concurrent_repairs_per_unit:
                    raise ValueError(
                        f"Split-brain repair concurrency for {uid!r}: "
                        f"{active_repairs} active UNDER_REPAIR records exceed "
                        f"max_concurrent_repairs_per_unit="
                        f"{self._config.max_concurrent_repairs_per_unit}",
                    )

                # Mobility single-authority cross-check
                if propulsion_recs:
                    any_prop_operational = any(
                        int(r["status"])
                        in (
                            int(MaintenanceStatus.OPERATIONAL),
                            int(MaintenanceStatus.MAINTENANCE_DUE),
                        )
                        and bool(r["operational"])
                        for r in propulsion_recs
                    )
                    expected_speed = (
                        staged_speeds[uid] if any_prop_operational else 0.0
                    )
                    if not math.isclose(
                        float(unit.max_speed),
                        expected_speed,
                        rel_tol=0.0,
                        abs_tol=1e-9,
                    ):
                        raise ValueError(
                            f"Split-brain mobility state for {uid!r}: "
                            f"unit.max_speed={unit.max_speed}, expected "
                            f"{expected_speed} from propulsion maintenance state",
                        )

                # Live weapon state cross-validation
                if expected_weapon_states is not None and uid in expected_weapon_states:
                    for attachment, saved_wpn in expected_weapon_states[uid]:
                        weapon = (
                            attachment.weapon
                            if hasattr(attachment, "weapon")
                            else attachment[0]
                        )
                        wpn_eq = getattr(weapon, "equipment", None)
                        if wpn_eq is None:
                            continue
                        rec = unit_recs.get(wpn_eq.equipment_id)
                        if rec is None:
                            raise ValueError(
                                f"Checkpoint weapon {weapon.weapon_id!r} on {uid!r} "
                                f"references missing maintenance record "
                                f"{wpn_eq.equipment_id!r}",
                            )
                        if not math.isclose(
                            float(saved_wpn["equipment_condition"]),
                            float(rec["condition"]),
                            rel_tol=0.0,
                            abs_tol=1e-12,
                        ) or bool(saved_wpn["equipment_operational"]) is not bool(
                            rec["operational"],
                        ):
                            raise ValueError(
                                f"Split-brain weapon/maintenance state for "
                                f"{uid!r}/{wpn_eq.equipment_id!r}",
                            )

                # Live sensor state cross-validation
                if expected_sensor_states is not None and uid in expected_sensor_states:
                    for attachment, saved_sns in expected_sensor_states[uid]:
                        sensor = (
                            attachment.sensor
                            if hasattr(attachment, "sensor")
                            else attachment
                        )
                        sns_eq = getattr(sensor, "equipment", None)
                        if sns_eq is None:
                            continue
                        rec = unit_recs.get(sns_eq.equipment_id)
                        if rec is None:
                            raise ValueError(
                                f"Checkpoint sensor {sensor.sensor_id!r} on {uid!r} "
                                f"references missing maintenance record "
                                f"{sns_eq.equipment_id!r}",
                            )
                        if not math.isclose(
                            float(saved_sns["equipment_condition"]),
                            float(rec["condition"]),
                            rel_tol=0.0,
                            abs_tol=1e-12,
                        ) or bool(saved_sns["equipment_operational"]) is not bool(
                            rec["operational"],
                        ):
                            raise ValueError(
                                f"Split-brain sensor/maintenance state for "
                                f"{uid!r}/{sns_eq.equipment_id!r}",
                            )

        # Active Class IX reservation cross-validation against StockpileManager
        if expected_stockpile_state is not None:
            raw_maxima = expected_stockpile_state.get("unit_max_supplies", {})
            class_ix_key = str(int(SupplyClass.CLASS_IX))
            for uid, unit_recs in sorted(staged_records.items()):
                unit_max_ix = (
                    raw_maxima.get(uid, {}).get(class_ix_key, {})
                    if isinstance(raw_maxima, Mapping)
                    else {}
                )
                for eq_id, rec in sorted(unit_recs.items()):
                    res_qty = float(rec["reserved_spares_qty"])
                    res_item = rec["reserved_spares_item_id"]
                    if res_qty > 0.0:
                        if res_item not in unit_max_ix:
                            raise ValueError(
                                f"Split-brain Class IX reservation for "
                                f"{uid!r}/{eq_id!r}: item {res_item!r} is not "
                                "declared in StockpileManager unit_max_supplies",
                            )
                        max_allowed = float(unit_max_ix[res_item])
                        if res_qty > max_allowed + 1e-9:
                            raise ValueError(
                                f"Split-brain Class IX reservation for "
                                f"{uid!r}/{eq_id!r}: reserved {res_qty} exceeds "
                                f"unit maximum {max_allowed}",
                            )

    @staticmethod
    def _record_from_state_dict(
        rd: Mapping[str, Any],
        *,
        bound_equipment: EquipmentItem | None = None,
    ) -> MaintenanceRecord:
        return MaintenanceRecord(
            unit_id=rd["unit_id"],
            equipment_id=rd["equipment_id"],
            status=MaintenanceStatus(rd["status"]),
            hours_since_maintenance=rd["hours_since_maintenance"],
            maintenance_due_hours=rd["maintenance_due_hours"],
            repair_start_time=rd["repair_start_time"],
            estimated_repair_hours=rd["estimated_repair_hours"],
            repair_elapsed=rd["repair_elapsed"],
            condition=rd["condition"],
            operational=rd["operational"],
            equipment_category=(
                None
                if rd["equipment_category"] is None
                else EquipmentCategory(rd["equipment_category"])
            ),
            unit_domain=(
                None if rd["unit_domain"] is None else Domain(rd["unit_domain"])
            ),
            required_spares_item_id=rd["required_spares_item_id"],
            fault_detected_time_hours=rd["fault_detected_time_hours"],
            priority=rd["priority"],
            reserved_spares_item_id=rd["reserved_spares_item_id"],
            reserved_spares_qty=rd["reserved_spares_qty"],
            consumed_spares_qty=rd["consumed_spares_qty"],
            parts_shortage_reported=rd["parts_shortage_reported"],
            last_failure_reason=rd["last_failure_reason"],
            bound_equipment=bound_equipment,
        )

    def commit_state(
        self,
        plan: MaintenanceRestorePlan,
        *,
        live_units: Mapping[str, Unit] | None = None,
    ) -> None:
        """Atomically commit a validated checkpoint restore plan and rebind live items."""
        if not isinstance(plan, MaintenanceRestorePlan):
            raise TypeError("plan must be a MaintenanceRestorePlan")
        if (
            plan.owner_token is not self._plan_owner_token
            or plan.fingerprint != _plan_fingerprint(_restore_plan_payload(plan))
        ):
            raise ValueError(
                "Maintenance restore plan is foreign or was mutated",
            )
        if plan.runtime_owned is not self._runtime_owned:
            raise ValueError(
                "Maintenance restore plan runtime_owned disagrees with engine",
            )

        rebound_units: dict[str, Unit] = {}
        restored_records: dict[str, dict[str, MaintenanceRecord]] = {}
        for uid, unit_recs in sorted(plan.records.items()):
            live_unit = None if live_units is None else live_units.get(uid)
            if self._runtime_owned and live_units is not None:
                if live_unit is None:
                    raise ValueError(
                        f"Maintenance commit missing live Unit for {uid!r}",
                    )
                eq_by_id = {eq.equipment_id: eq for eq in live_unit.equipment}
                rebound_units[uid] = live_unit
            else:
                eq_by_id = {}
                if live_unit is not None:
                    rebound_units[uid] = live_unit
                    eq_by_id = {eq.equipment_id: eq for eq in live_unit.equipment}
            restored_unit: dict[str, MaintenanceRecord] = {}
            for eq_id, rd in sorted(unit_recs.items()):
                bound_eq = eq_by_id.get(eq_id)
                if self._runtime_owned and live_units is not None and bound_eq is None:
                    raise ValueError(
                        f"Maintenance commit missing live EquipmentItem "
                        f"{uid!r}/{eq_id!r}",
                    )
                restored_unit[eq_id] = self._record_from_state_dict(
                    rd,
                    bound_equipment=bound_eq,
                )
            restored_records[uid] = restored_unit

        restored_archives: dict[str, dict[str, dict[str, MaintenanceRecord]]] = {}
        restored_archive_speeds: dict[str, dict[str, float]] = {}
        for agg_id, arch_data in sorted(plan.suspended_archives.items()):
            restored_archives[agg_id] = {
                uid: {
                    eq_id: self._record_from_state_dict(rd, bound_equipment=None)
                    for eq_id, rd in sorted(unit_recs.items())
                }
                for uid, unit_recs in sorted(arch_data["records"].items())
            }
            restored_archive_speeds[agg_id] = dict(
                arch_data["unit_base_max_speeds"],
            )

        self._sim_time = plan.sim_time
        self._subsystem_shapes = dict(plan.subsystem_shapes)
        self._unit_base_max_speeds = dict(plan.unit_base_max_speeds)
        self._records = restored_records
        self._bound_units = rebound_units
        self._suspended_archives = restored_archives
        self._suspended_unit_base_max_speeds = restored_archive_speeds

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Any]]] | None
        ) = None,
        expected_weapon_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_sensor_states: (
            Mapping[str, Sequence[tuple[Any, Mapping[str, Any]]]] | None
        ) = None,
        expected_stockpile_state: Mapping[str, Any] | None = None,
        expected_aggregate_constituents: Mapping[str, Sequence[str]] | None = None,
        expected_archived_equipment_states: (
            Mapping[str, Mapping[str, Mapping[str, Mapping[str, Any]]]] | None
        ) = None,
        live_units: Mapping[str, Unit] | None = None,
        allow_legacy_state: bool | None = None,
    ) -> None:
        """Validate and atomically restore maintenance state."""
        legacy_allowed = (
            (not self._runtime_owned)
            if allow_legacy_state is None
            else allow_legacy_state
        )
        plan = self.stage_state(
            state,
            expected_units=expected_units,
            expected_equipment_states=expected_equipment_states,
            expected_weapon_states=expected_weapon_states,
            expected_sensor_states=expected_sensor_states,
            expected_stockpile_state=expected_stockpile_state,
            expected_aggregate_constituents=expected_aggregate_constituents,
            expected_archived_equipment_states=expected_archived_equipment_states,
            allow_legacy_state=legacy_allowed,
        )
        self.commit_state(
            plan,
            live_units=live_units if live_units is not None else expected_units,
        )


__all__ = [
    "CANONICAL_CLASS_IX_ITEMS",
    "CLASS_IX_ITEM_AVIATION",
    "CLASS_IX_ITEM_ELECTRONICS",
    "CLASS_IX_ITEM_GROUND",
    "CLASS_IX_ITEM_NAVAL",
    "MaintenanceCancelledEvent",
    "MaintenanceConfig",
    "MaintenanceEngine",
    "MaintenanceFailedEvent",
    "MaintenancePriority",
    "MaintenanceRecord",
    "MaintenanceRegistrationPlan",
    "MaintenanceRestorePlan",
    "MaintenanceStatus",
    "class_ix_item_for_equipment",
    "maintenance_priority_for",
]
