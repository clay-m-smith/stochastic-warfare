"""Medical system — triage, evacuation, M/M/c treatment, Class VIII supply, RTD/DOW.

Doctrinal and quantitative basis (see ``docs/specs/medical-lifecycle.md``):
- Roles of Care (Role 1 Aid Station, Role 2/3 Field & Rear Hospital): FM 4-02, JP 4-02.
- Triage categories (T1 Immediate > T2 Delayed > T3 Minimal > T4 Expectant) and
  evacuation precedence/modes: ATP 4-02.2.
- Golden Hour piecewise pre-hospital mortality hazard: Bellamy (1984), *Mil. Med.*
  149(2):55-62; Kotwal et al. (2016), *JAMA Surg.* 151(1):15-24.
- Class VIII consumption per casualty: JP 4-02 (3.0 RBC/WIA), ATP 4-02.1, JTS DCR CPG #18.
- M/M/c priority queueing, staff capacity, overwhelm surge, and Erlang-k service:
  Gross, Shortle, Thompson & Harris, *Fundamentals of Queueing Theory*.
"""

from __future__ import annotations

import copy
import enum
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, field_validator

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.events import PersonnelCasualtyEvent
from stochastic_warfare.entities.personnel import (
    CrewMember,
    CrewRole,
    InjuryState,
    PersonnelManager,
    _ROLE_WEIGHTS,
)
from stochastic_warfare.logistics.config import (
    ClassVIIIConsumptionProfileConfig,
    EvacuationMode,
    MedicalLogisticsConfig,
    TriagePolicy,
)
from stochastic_warfare.logistics.events import (
    CasualtyEvacuatedEvent,
    CasualtyTreatedEvent,
    ReturnToDutyEvent,
)
from stochastic_warfare.logistics.stockpile import StockpileManager
from stochastic_warfare.logistics.supply_classes import SupplyClass, SupplyItemLoader

logger = get_logger(__name__)

_MEDICAL_CHECKPOINT_SCHEMA_VERSION = 2

_VALID_CASUALTY_STATUSES: frozenset[str] = frozenset({
    "AWAITING_EVACUATION",
    "EVACUATING",
    "AWAITING_BED",
    "AWAITING_TRIAGE",
    "AWAITING_TREATMENT",
    "AWAITING_SUPPLIES",
    "IN_TREATMENT",
    "TREATED",
    "DIED_OF_WOUNDS",
})

_ADMITTED_BED_STATUSES: frozenset[str] = frozenset({
    "AWAITING_TRIAGE",
    "AWAITING_TREATMENT",
    "AWAITING_SUPPLIES",
    "IN_TREATMENT",
})

_PRE_TREATMENT_HAZARD_STATUSES: frozenset[str] = frozenset({
    "AWAITING_EVACUATION",
    "EVACUATING",
    "AWAITING_BED",
    "AWAITING_TRIAGE",
    "AWAITING_TREATMENT",
    "AWAITING_SUPPLIES",
})

_VALID_OUTCOMES: frozenset[str] = frozenset({
    "RTD",
    "PERMANENT_LOSS",
    "DIED_OF_WOUNDS",
})

_DAMAGE_SEVERITY_TO_INJURY: dict[str, InjuryState] = {
    "minor": InjuryState.MINOR_WOUND,
    "serious": InjuryState.SERIOUS_WOUND,
    "critical": InjuryState.CRITICAL,
    "kia": InjuryState.KIA,
}


# ---------------------------------------------------------------------------
# Phase 125 lifecycle events (frozen, JSON-native scalars, ModuleId.LOGISTICS)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CasualtyAdmittedEvent(Event):
    """Published when a casualty is admitted to a medical treatment facility."""

    unit_id: str
    member_id: str
    facility_id: str
    facility_type: int
    triage_priority: int
    severity: int


@dataclass(frozen=True)
class CasualtyDiedOfWoundsEvent(Event):
    """Published when a wounded casualty dies of wounds during evacuation or care."""

    unit_id: str
    member_id: str
    facility_id: str | None
    stage: str
    cause: str


@dataclass(frozen=True)
class MedicalSupplyShortageEvent(Event):
    """Published when a facility lacks required Class VIII supplies to treat a patient."""

    unit_id: str
    member_id: str
    facility_id: str
    depot_id: str
    missing_items: str


@dataclass(frozen=True)
class MedicalCapacityOverflowEvent(Event):
    """Published when an arriving casualty cannot be admitted due to bed exhaustion."""

    unit_id: str
    member_id: str
    facility_id: str
    current_patients: int
    capacity: int


@dataclass(frozen=True)
class MedicalEvacuationFailedEvent(Event):
    """Published when no operational evacuation corridor exists for a casualty."""

    unit_id: str
    member_id: str
    origin_facility_id: str | None
    reason: str


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class MedicalFacilityType(enum.IntEnum):
    """Echelons of medical care (FM 4-02 / JP 4-02)."""

    POINT_OF_INJURY = 0
    AID_STATION = 1
    FIELD_HOSPITAL = 2
    REAR_HOSPITAL = 3


class TriagePriority(enum.IntEnum):
    """Triage categories (lower value = higher clinical priority, ATP 4-02.2)."""

    IMMEDIATE = 0  # T1
    DELAYED = 1  # T2
    MINIMAL = 2  # T3
    EXPECTANT = 3  # T4


# Severity -> TriagePriority mapping
_SEVERITY_TO_TRIAGE: dict[int, TriagePriority] = {
    1: TriagePriority.MINIMAL,  # MINOR_WOUND
    2: TriagePriority.DELAYED,  # SERIOUS_WOUND
    3: TriagePriority.IMMEDIATE,  # CRITICAL
}


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class MedicalFacility:
    """A Role 1–3 medical treatment facility."""

    facility_id: str
    facility_type: MedicalFacilityType
    position: Position
    capacity: int
    current_patients: int = 0
    side: str = "blue"
    staff_count: int | None = None
    supply_depot_id: str | None = None
    condition: float = 1.0
    treatment_hours_minor: float | None = None
    treatment_hours_serious: float | None = None
    treatment_hours_critical: float | None = None

    def __post_init__(self) -> None:
        if self.staff_count is None:
            self.staff_count = max(1, int(self.capacity))


@dataclass
class EvacuationAsset:
    """A runtime medical evacuation asset pool."""

    asset_id: str
    side: str
    mode: EvacuationMode
    speed_mps: float
    patient_capacity: int
    loading_delay_seconds: float = 300.0
    max_range_m: float | None = None
    in_transit_patients: int = 0


@dataclass
class EvacuationRoute:
    """A runtime medical evacuation corridor."""

    route_id: str
    side: str
    asset_id: str
    to_facility_id: str
    from_facility_id: str | None = None
    unit_types: tuple[str, ...] | None = None
    condition: float = 1.0


@dataclass
class CasualtyRecord:
    """Track a single casualty through evacuation, triage, treatment, and disposition."""

    unit_id: str
    member_id: str
    severity: int  # InjuryState value (1..3)
    facility_id: str | None = None
    triage_priority: TriagePriority = TriagePriority.DELAYED
    treatment_start: float | None = None
    estimated_completion: float | None = None
    outcome: str | None = None  # RTD, PERMANENT_LOSS, DIED_OF_WOUNDS
    status: str = "AWAITING_TRIAGE"
    side: str = "blue"
    unit_type: str = ""
    origin_position: Position | None = None
    injury_time: float = 0.0
    admission_time: float | None = None
    triage_ready_time: float | None = None
    evacuation_route_id: str | None = None
    evacuation_asset_id: str | None = None
    evacuation_origin_facility_id: str | None = None
    evacuation_target_facility_id: str | None = None
    evacuation_arrival_time: float | None = None
    has_organic_medic: bool = False
    stabilized_at_role1: bool = False
    class_viii_consumed: dict[str, float] = field(default_factory=dict)
    supply_shortage_reported: bool = False
    overflow_reported: bool = False
    evacuation_failed_reported: bool = False
    episode: int = 1


@dataclass(frozen=True)
class BattleCasualtyCommitResult:
    """Summary of one atomic battle-hit personnel + medical commit."""

    unit_id: str
    kia_member_ids: tuple[str, ...]
    wounded_records: tuple[CasualtyRecord, ...]


@dataclass(frozen=True)
class MedicalEngineStatePlan:
    """Validated, owner-bound atomic checkpoint restore plan for MedicalEngine."""

    owner_id: int
    fingerprint: str
    sim_time: float
    facilities: tuple[tuple[str, MedicalFacility], ...]
    evacuation_assets: tuple[tuple[str, EvacuationAsset], ...]
    evacuation_routes: tuple[tuple[str, EvacuationRoute], ...]
    casualties: tuple[tuple[str, CasualtyRecord], ...]
    archived_casualties: tuple[CasualtyRecord, ...]


# ---------------------------------------------------------------------------
# YAML-loaded facility definitions
# ---------------------------------------------------------------------------


class MedicalFacilityDefinition(BaseModel):
    """Medical facility specification loaded from YAML."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    facility_type: str
    display_name: str
    default_capacity: int
    treatment_hours_minor: float = 2.0
    treatment_hours_serious: float = 8.0
    treatment_hours_critical: float = 24.0

    @field_validator("facility_type", "display_name")
    @classmethod
    def _nonempty_str(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError("field must be a non-empty trimmed string")
        return value

    @field_validator("default_capacity", mode="before")
    @classmethod
    def _positive_capacity(cls, value: Any) -> int:
        if type(value) is not int or value < 1:
            raise ValueError("default_capacity must be a positive integer")
        return value

    @field_validator(
        "treatment_hours_minor",
        "treatment_hours_serious",
        "treatment_hours_critical",
        mode="before",
    )
    @classmethod
    def _positive_hours(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("treatment_hours must be a finite positive number")
        normalized = float(value)
        if not math.isfinite(normalized) or normalized <= 0.0:
            raise ValueError("treatment_hours must be a finite positive number")
        return normalized


class MedicalFacilityLoader:
    """Load ``MedicalFacilityDefinition`` from YAML files."""

    def __init__(self, data_dir: Path | None = None) -> None:
        if data_dir is None:
            data_dir = (
                Path(__file__).resolve().parents[2]
                / "data"
                / "logistics"
                / "medical_facilities"
            )
        self._data_dir = Path(data_dir)
        self._definitions: dict[str, MedicalFacilityDefinition] = {}

    def load_definition(self, path: Path) -> MedicalFacilityDefinition:
        import yaml

        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        defn = MedicalFacilityDefinition.model_validate(data)
        self._definitions[defn.facility_type] = defn
        return defn

    def load_all(self) -> None:
        for path in sorted(self._data_dir.rglob("*.yaml")):
            self.load_definition(path)
        logger.info("Loaded %d medical facility definitions", len(self._definitions))

    def get_definition(self, facility_type: str) -> MedicalFacilityDefinition:
        return self._definitions[facility_type]

    def definitions(self) -> dict[str, MedicalFacilityDefinition]:
        return {key: self._definitions[key] for key in sorted(self._definitions)}

    def available_types(self) -> list[str]:
        return sorted(self._definitions.keys())


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class MedicalConfig(BaseModel):
    """Tuning parameters for medical engine.

    Treatment durations are owned by ``EraRuntimeContract`` in production runs.
    """

    model_config = ConfigDict(frozen=True)

    evacuation_speed_mps: float = 5.0
    triage_time_hours: float = 0.083  # ~5 minutes
    treatment_hours_minor: float = 2.0
    treatment_hours_serious: float = 8.0
    treatment_hours_critical: float = 24.0
    rtd_probability_minor: float = 0.9
    rtd_probability_serious: float = 0.4
    rtd_probability_critical: float = 0.1
    overwhelm_threshold: float = 0.8
    overwhelm_time_multiplier: float = 2.0
    overwhelm_rtd_penalty: float = 0.5  # multiply RTD probability by this

    # 12b-4: Erlang service time
    erlang_shape_k: int = 1
    """Erlang shape parameter k. k=1 = deterministic/mean (MVP default).
    k>1 = Gamma(k, mean/k) stochastic durations with variance mean^2 / k."""


_DEFAULT_MEDICAL_CONFIG = MedicalConfig()


# ---------------------------------------------------------------------------
# Pure validation / serialization helpers
# ---------------------------------------------------------------------------


def casualty_key(unit_id: str, member_id: str) -> str:
    """Canonical composite key for unit-scoped crew member identity."""
    return f"{unit_id}::{member_id}"


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _require_finite_float(value: Any, label: str, *, min_value: float | None = None, max_value: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    normalized = float(value)
    if not math.isfinite(normalized):
        raise ValueError(f"{label} must be finite")
    if min_value is not None and normalized < min_value:
        raise ValueError(f"{label} must be >= {min_value:g}")
    if max_value is not None and normalized > max_value:
        raise ValueError(f"{label} must be <= {max_value:g}")
    return normalized


def _require_strict_int(value: Any, label: str, *, min_value: int | None = None, max_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{label} must be >= {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{label} must be <= {max_value}")
    return value


def _require_nonempty_str(value: Any, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty trimmed string")
    return value


def _require_position(value: Any, label: str) -> Position:
    if not isinstance(value, (list, tuple)) or len(value) not in (2, 3):
        raise ValueError(f"{label} must be a 2- or 3-element ENU coordinate sequence")
    coords = [_require_finite_float(coord, f"{label}[{idx}]") for idx, coord in enumerate(value)]
    return Position(coords[0], coords[1], coords[2] if len(coords) == 3 else 0.0)


def _position_dist_m(a: Position, b: Position) -> float:
    return math.dist((a.easting, a.northing, a.altitude), (b.easting, b.northing, b.altitude))


def _serialize_facility(f: MedicalFacility) -> dict[str, Any]:
    return {
        "facility_id": f.facility_id,
        "facility_type": int(f.facility_type),
        "position": [float(f.position.easting), float(f.position.northing), float(f.position.altitude)],
        "capacity": int(f.capacity),
        "current_patients": int(f.current_patients),
        "side": f.side,
        "staff_count": int(f.staff_count if f.staff_count is not None else f.capacity),
        "supply_depot_id": f.supply_depot_id,
        "condition": float(f.condition),
        "treatment_hours_minor": f.treatment_hours_minor,
        "treatment_hours_serious": f.treatment_hours_serious,
        "treatment_hours_critical": f.treatment_hours_critical,
    }


def _serialize_asset(a: EvacuationAsset) -> dict[str, Any]:
    return {
        "asset_id": a.asset_id,
        "side": a.side,
        "mode": a.mode.value,
        "speed_mps": float(a.speed_mps),
        "patient_capacity": int(a.patient_capacity),
        "loading_delay_seconds": float(a.loading_delay_seconds),
        "max_range_m": a.max_range_m,
        "in_transit_patients": int(a.in_transit_patients),
    }


def _serialize_route(r: EvacuationRoute) -> dict[str, Any]:
    return {
        "route_id": r.route_id,
        "side": r.side,
        "asset_id": r.asset_id,
        "to_facility_id": r.to_facility_id,
        "from_facility_id": r.from_facility_id,
        "unit_types": None if r.unit_types is None else list(r.unit_types),
        "condition": float(r.condition),
    }


def _serialize_casualty(c: CasualtyRecord, *, include_extended: bool) -> dict[str, Any]:
    base: dict[str, Any] = {
        "unit_id": c.unit_id,
        "member_id": c.member_id,
        "severity": int(c.severity),
        "facility_id": c.facility_id,
        "triage_priority": int(c.triage_priority),
        "treatment_start": c.treatment_start,
        "estimated_completion": c.estimated_completion,
        "outcome": c.outcome,
        "status": c.status,
    }
    if not include_extended:
        return base
    base.update({
        "side": c.side,
        "unit_type": c.unit_type,
        "origin_position": (
            None
            if c.origin_position is None
            else [
                float(c.origin_position.easting),
                float(c.origin_position.northing),
                float(c.origin_position.altitude),
            ]
        ),
        "injury_time": float(c.injury_time),
        "admission_time": c.admission_time,
        "triage_ready_time": c.triage_ready_time,
        "evacuation_route_id": c.evacuation_route_id,
        "evacuation_asset_id": c.evacuation_asset_id,
        "evacuation_origin_facility_id": c.evacuation_origin_facility_id,
        "evacuation_target_facility_id": c.evacuation_target_facility_id,
        "evacuation_arrival_time": c.evacuation_arrival_time,
        "has_organic_medic": bool(c.has_organic_medic),
        "stabilized_at_role1": bool(c.stabilized_at_role1),
        "class_viii_consumed": {
            key: float(c.class_viii_consumed[key])
            for key in sorted(c.class_viii_consumed)
        },
        "supply_shortage_reported": bool(c.supply_shortage_reported),
        "overflow_reported": bool(c.overflow_reported),
        "evacuation_failed_reported": bool(c.evacuation_failed_reported),
        "episode": int(c.episode),
    })
    return base


def _compute_golden_hour_dow_probability(
    *,
    injury_time: float,
    t0: float,
    t1: float,
    base_rate_per_hour: float,
    golden_hour_hours: float,
    post_golden_hour_multiplier: float,
    care_multiplier: float,
) -> float:
    """Tick-size-invariant piecewise Golden Hour pre-treatment DOW probability."""
    if base_rate_per_hour <= 0.0 or care_multiplier <= 0.0 or t1 <= t0:
        return 0.0
    tau0 = max(0.0, t0 - injury_time)
    tau1 = max(tau0, t1 - injury_time)
    if tau1 <= tau0:
        return 0.0
    dt_pre = max(0.0, min(tau1, golden_hour_hours) - tau0)
    dt_post = max(0.0, tau1 - max(tau0, golden_hour_hours))
    integrated_hazard = (
        care_multiplier
        * base_rate_per_hour
        * (dt_pre + post_golden_hour_multiplier * dt_post)
    )
    if integrated_hazard <= 0.0:
        return 0.0
    return min(1.0, max(0.0, -math.expm1(-integrated_hazard)))


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class MedicalEngine:
    """Process casualties through evacuation, triage, Class VIII treatment, and disposition.

    Parameters
    ----------
    event_bus : EventBus
        Publishes medical lifecycle events on ``ModuleId.LOGISTICS``.
    rng : numpy.random.Generator
        Deterministic PRNG stream (``ModuleId.LOGISTICS``).
    config : MedicalConfig | None
        Immutable treatment-duration and base tuning configuration.
    runtime_config : MedicalLogisticsConfig | None
        Opt-in scenario medical topology & doctrinal policy (Phase 125).
    facility_definitions : Mapping[str, MedicalFacilityDefinition] | None
        Catalog facility definitions loaded from ``data/logistics/medical_facilities/``.
    stockpile_manager : StockpileManager | None
        Authoritative Class VIII inventory owner when ``runtime_owned=True``.
    supply_item_loader : SupplyItemLoader | None
        Catalog loader used for Class VIII checkpoint/runtime item verification.
    runtime_owned : bool
        When True, enforces scenario-loaded topology, automatic battle-casualty
        admission, Class VIII depot coupling, and strict split-brain checkpointing.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: MedicalConfig | None = None,
        *,
        runtime_config: MedicalLogisticsConfig | None = None,
        facility_definitions: Mapping[str, MedicalFacilityDefinition] | None = None,
        stockpile_manager: StockpileManager | None = None,
        supply_item_loader: SupplyItemLoader | None = None,
        runtime_owned: bool = False,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or MedicalConfig()
        self._runtime_owned = bool(runtime_owned)
        self._runtime_config: MedicalLogisticsConfig | None = runtime_config
        self._stockpile_manager: StockpileManager | None = stockpile_manager
        self._supply_item_loader: SupplyItemLoader | None = supply_item_loader
        self._facilities: dict[str, MedicalFacility] = {}
        self._evacuation_assets: dict[str, EvacuationAsset] = {}
        self._evacuation_routes: dict[str, EvacuationRoute] = {}
        self._casualties: dict[str, CasualtyRecord] = {}  # keyed by member_id (latest/active)
        self._archived_casualties: list[CasualtyRecord] = []
        self._sim_time: float = 0.0
        self._configuration_fingerprint: str | None = None
        self._configured_facility_contracts: dict[str, dict[str, Any]] = {}
        self._configured_asset_contracts: dict[str, dict[str, Any]] = {}
        self._configured_route_contracts: dict[str, dict[str, Any]] = {}

        if self._runtime_owned:
            if runtime_config is None or not runtime_config.enabled:
                raise ValueError(
                    "runtime_owned MedicalEngine requires an enabled MedicalLogisticsConfig",
                )
            if facility_definitions is None:
                raise ValueError(
                    "runtime_owned MedicalEngine requires loaded MedicalFacilityDefinition catalog",
                )
            self._initialize_runtime_topology(runtime_config, facility_definitions)

    def _initialize_runtime_topology(
        self,
        runtime_config: MedicalLogisticsConfig,
        facility_definitions: Mapping[str, MedicalFacilityDefinition],
    ) -> None:
        for fac_cfg in sorted(runtime_config.facilities, key=lambda f: f.facility_id):
            defn = facility_definitions.get(fac_cfg.facility_type)
            if defn is None:
                raise ValueError(
                    f"Medical facility {fac_cfg.facility_id!r} references "
                    f"unloaded catalog type {fac_cfg.facility_type!r}",
                )
            effective_capacity = (
                fac_cfg.capacity
                if fac_cfg.capacity is not None
                else defn.default_capacity
            )
            if fac_cfg.staff_count > effective_capacity:
                raise ValueError(
                    f"Medical facility {fac_cfg.facility_id!r} staff_count "
                    f"({fac_cfg.staff_count}) exceeds effective capacity ({effective_capacity})",
                )
            pos = Position(
                float(fac_cfg.position[0]),
                float(fac_cfg.position[1]),
                float(fac_cfg.position[2]) if len(fac_cfg.position) == 3 else 0.0,
            )
            facility = MedicalFacility(
                facility_id=fac_cfg.facility_id,
                facility_type=MedicalFacilityType[fac_cfg.facility_type],
                position=pos,
                capacity=effective_capacity,
                current_patients=0,
                side=fac_cfg.side,
                staff_count=fac_cfg.staff_count,
                supply_depot_id=fac_cfg.supply_depot_id,
                condition=float(fac_cfg.condition),
                treatment_hours_minor=float(defn.treatment_hours_minor),
                treatment_hours_serious=float(defn.treatment_hours_serious),
                treatment_hours_critical=float(defn.treatment_hours_critical),
            )
            self._facilities[facility.facility_id] = facility
            self._configured_facility_contracts[facility.facility_id] = {
                "facility_id": facility.facility_id,
                "facility_type": int(facility.facility_type),
                "position": [pos.easting, pos.northing, pos.altitude],
                "capacity": effective_capacity,
                "side": facility.side,
                "staff_count": facility.staff_count,
                "supply_depot_id": facility.supply_depot_id,
                "treatment_hours_minor": facility.treatment_hours_minor,
                "treatment_hours_serious": facility.treatment_hours_serious,
                "treatment_hours_critical": facility.treatment_hours_critical,
            }

        for asset_cfg in sorted(runtime_config.evacuation_assets, key=lambda a: a.asset_id):
            asset = EvacuationAsset(
                asset_id=asset_cfg.asset_id,
                side=asset_cfg.side,
                mode=EvacuationMode[asset_cfg.mode],
                speed_mps=float(asset_cfg.speed_mps),
                patient_capacity=int(asset_cfg.patient_capacity),
                loading_delay_seconds=float(asset_cfg.loading_delay_seconds),
                max_range_m=asset_cfg.max_range_m,
                in_transit_patients=0,
            )
            self._evacuation_assets[asset.asset_id] = asset
            self._configured_asset_contracts[asset.asset_id] = {
                "asset_id": asset.asset_id,
                "side": asset.side,
                "mode": asset.mode.value,
                "speed_mps": asset.speed_mps,
                "patient_capacity": asset.patient_capacity,
                "loading_delay_seconds": asset.loading_delay_seconds,
                "max_range_m": asset.max_range_m,
            }

        for route_cfg in sorted(runtime_config.evacuation_routes, key=lambda r: r.route_id):
            route = EvacuationRoute(
                route_id=route_cfg.route_id,
                side=route_cfg.side,
                asset_id=route_cfg.asset_id,
                to_facility_id=route_cfg.to_facility_id,
                from_facility_id=route_cfg.from_facility_id,
                unit_types=(
                    None
                    if route_cfg.unit_types is None
                    else tuple(route_cfg.unit_types)
                ),
                condition=float(route_cfg.condition),
            )
            self._evacuation_routes[route.route_id] = route
            self._configured_route_contracts[route.route_id] = {
                "route_id": route.route_id,
                "side": route.side,
                "asset_id": route.asset_id,
                "to_facility_id": route.to_facility_id,
                "from_facility_id": route.from_facility_id,
                "unit_types": None if route.unit_types is None else list(route.unit_types),
            }

        self._configuration_fingerprint = _canonical_sha256({
            "runtime_config": runtime_config.model_dump(mode="json"),
            "era_durations": {
                "treatment_hours_minor": self._config.treatment_hours_minor,
                "treatment_hours_serious": self._config.treatment_hours_serious,
                "treatment_hours_critical": self._config.treatment_hours_critical,
            },
            "facilities": self._configured_facility_contracts,
        })

    @property
    def config(self) -> MedicalConfig:
        """Return the immutable runtime configuration."""
        return self._config

    @property
    def runtime_owned(self) -> bool:
        """Return whether automatic scenario-loaded medical lifecycle is enabled."""
        return self._runtime_owned

    @property
    def runtime_config(self) -> MedicalLogisticsConfig | None:
        """Return the typed scenario medical configuration if runtime-owned."""
        return self._runtime_config

    @property
    def configuration_fingerprint(self) -> str | None:
        """Return the deterministic SHA-256 fingerprint of loaded medical topology."""
        return self._configuration_fingerprint

    def list_facilities(self, side: str | None = None) -> list[MedicalFacility]:
        """Return registered facilities in deterministic order."""
        return [
            self._facilities[fid]
            for fid in sorted(self._facilities)
            if side is None or self._facilities[fid].side == side
        ]

    def list_evacuation_assets(self, side: str | None = None) -> list[EvacuationAsset]:
        """Return evacuation asset pools in deterministic order."""
        return [
            self._evacuation_assets[aid]
            for aid in sorted(self._evacuation_assets)
            if side is None or self._evacuation_assets[aid].side == side
        ]

    def list_evacuation_routes(self, side: str | None = None) -> list[EvacuationRoute]:
        """Return evacuation routes in deterministic order."""
        return [
            self._evacuation_routes[rid]
            for rid in sorted(self._evacuation_routes)
            if side is None or self._evacuation_routes[rid].side == side
        ]

    def register_facility(self, facility: MedicalFacility) -> None:
        """Register a medical facility (legacy/manual boundary only)."""
        if self._runtime_owned:
            raise RuntimeError(
                "MedicalEngine is runtime-owned; medical facilities must be "
                "declared in scenario logistics.medical configuration",
            )
        self._facilities[facility.facility_id] = facility

    def get_facility(self, facility_id: str) -> MedicalFacility:
        """Return a facility; raises ``KeyError`` if not found."""
        return self._facilities[facility_id]

    def get_evacuation_asset(self, asset_id: str) -> EvacuationAsset:
        """Return an evacuation asset pool; raises ``KeyError`` if not found."""
        return self._evacuation_assets[asset_id]

    def get_evacuation_route(self, route_id: str) -> EvacuationRoute:
        """Return an evacuation route; raises ``KeyError`` if not found."""
        return self._evacuation_routes[route_id]

    def _record_key(self, unit_id: str, member_id: str) -> str:
        return casualty_key(unit_id, member_id) if self._runtime_owned else member_id

    def is_member_in_care(
        self,
        member_id: str,
        *,
        unit_id: str | None = None,
    ) -> bool:
        """Return whether a crew member is actively in medical evacuation or treatment."""
        key = self._record_key(unit_id, member_id) if unit_id is not None else member_id
        record = self._casualties.get(key)
        return record is not None and record.outcome is None

    def is_member_permanently_unavailable(
        self,
        member_id: str,
        *,
        unit_id: str | None = None,
    ) -> bool:
        """Return whether a crew member is in care or permanently lost/DOW."""
        key = self._record_key(unit_id, member_id) if unit_id is not None else member_id
        record = self._casualties.get(key)
        if record is None:
            return False
        return record.outcome is None or record.outcome in ("DIED_OF_WOUNDS", "PERMANENT_LOSS")

    def receive_casualty(
        self,
        unit_id: str,
        member_id: str,
        severity: int,
        facility_id: str | None = None,
    ) -> CasualtyRecord:
        """Receive a new casualty into the medical system (legacy/manual boundary only)."""
        if self._runtime_owned:
            raise RuntimeError(
                "MedicalEngine is runtime-owned; battle casualties must enter "
                "through commit_battle_casualties()",
            )
        triage = _SEVERITY_TO_TRIAGE.get(severity, TriagePriority.EXPECTANT)
        record = CasualtyRecord(
            unit_id=unit_id,
            member_id=member_id,
            severity=severity,
            facility_id=facility_id,
            triage_priority=triage,
        )
        self._casualties[member_id] = record

        if facility_id and facility_id in self._facilities:
            self._facilities[facility_id].current_patients += 1

        logger.debug(
            "Casualty %s/%s received (severity=%d, priority=%s)",
            unit_id, member_id, severity, triage.name,
        )
        return record

    # ------------------------------------------------------------------
    # Authoritative single-commit battle casualty intake (Phase 125)
    # ------------------------------------------------------------------

    def commit_battle_casualties(
        self,
        unit: Any,
        *,
        timestamp: datetime,
        damage_result: Any | None = None,
        aggregate_casualties: int = 0,
        event_bus: EventBus | None = None,
    ) -> BattleCasualtyCommitResult:
        """Commit real battle casualties ONCE into Unit.personnel and MedicalEngine.

        Never double-counts deaths, wounded strength, or active crew:
        - Only crew members currently effective and not in active medical care
          are eligible.
        - KIA members are marked ``InjuryState.KIA`` on ``unit.personnel`` and
          never admitted to medical treatment queues.
        - WIA members (``MINOR_WOUND``, ``SERIOUS_WOUND``, ``CRITICAL``) are
          marked on ``unit.personnel`` and admitted once into ``MedicalEngine``
          with immediate evacuation routing from ``unit.position``.
        """
        if not self._runtime_owned:
            raise RuntimeError(
                "commit_battle_casualties() requires an enabled runtime_owned MedicalEngine",
            )
        if not isinstance(timestamp, datetime):
            raise TypeError("battle casualty timestamp must be a datetime")

        personnel: list[CrewMember] = list(getattr(unit, "personnel", ()))
        if not personnel:
            return BattleCasualtyCommitResult(
                unit_id=unit.entity_id,
                kia_member_ids=(),
                wounded_records=(),
            )

        eligible_by_index: dict[int, CrewMember] = {
            idx: member
            for idx, member in enumerate(personnel)
            if member.is_effective()
            and not self.is_member_permanently_unavailable(
                member.member_id,
                unit_id=unit.entity_id,
            )
        }
        if not eligible_by_index:
            return BattleCasualtyCommitResult(
                unit_id=unit.entity_id,
                kia_member_ids=(),
                wounded_records=(),
            )

        selected: list[tuple[CrewMember, InjuryState]] = []
        if damage_result is not None and getattr(damage_result, "ammo_cookoff", False):
            # Catastrophic ammunition cook-off kills all remaining present crew.
            for idx in sorted(eligible_by_index):
                selected.append((eligible_by_index[idx], InjuryState.KIA))
        elif damage_result is not None and getattr(damage_result, "casualties", None):
            seen_ids: set[str] = set()
            for cas in damage_result.casualties:
                idx = getattr(cas, "member_index", -1)
                member = eligible_by_index.get(idx)
                if member is None or member.member_id in seen_ids:
                    continue
                severity_str = str(getattr(cas, "severity", "serious")).lower()
                injury = _DAMAGE_SEVERITY_TO_INJURY.get(
                    severity_str,
                    InjuryState.SERIOUS_WOUND,
                )
                seen_ids.add(member.member_id)
                selected.append((member, injury))
        elif damage_result is not None and getattr(damage_result, "damage_fraction", 0.0) > 0.0:
            damage_fraction = float(damage_result.damage_fraction)
            ordered_candidates = sorted(
                eligible_by_index.items(),
                key=lambda item: (
                    _ROLE_WEIGHTS.get(item[1].role, 1.0),
                    -item[0],
                    item[1].member_id,
                ),
            )
            n_hits = max(
                1,
                min(
                    len(ordered_candidates),
                    int(math.ceil(damage_fraction * len(ordered_candidates) * 0.5)),
                ),
            )
            p_kia = min(0.35, max(0.05, 0.10 + 0.20 * damage_fraction))
            for _idx, member in ordered_candidates[:n_hits]:
                selected.append((member, self._sample_battle_severity(p_kia)))
        elif aggregate_casualties > 0:
            ordered_candidates = sorted(
                eligible_by_index.items(),
                key=lambda item: (
                    _ROLE_WEIGHTS.get(item[1].role, 1.0),
                    -item[0],
                    item[1].member_id,
                ),
            )
            n_hits = min(len(ordered_candidates), int(aggregate_casualties))
            for _idx, member in ordered_candidates[:n_hits]:
                selected.append((member, self._sample_battle_severity(0.20)))

        if not selected:
            return BattleCasualtyCommitResult(
                unit_id=unit.entity_id,
                kia_member_ids=(),
                wounded_records=(),
            )

        bus = event_bus if event_bus is not None else self._event_bus
        unit_side = unit.side if isinstance(unit.side, str) else unit.side.value
        unit_type = str(getattr(unit, "unit_type", ""))
        unit_pos = Position(
            float(unit.position.easting),
            float(unit.position.northing),
            float(unit.position.altitude),
        )

        # Stage authoritative personnel updates first so organic medic check sees
        # post-hit crew state accurately.
        kia_ids: list[str] = []
        wounded_victims: list[tuple[CrewMember, InjuryState]] = []
        pending_events: list[Event] = []

        for member, injury in selected:
            PersonnelManager.apply_casualty(unit.personnel, member.member_id, injury)
            pending_events.append(
                PersonnelCasualtyEvent(
                    timestamp=timestamp,
                    source=ModuleId.COMBAT,
                    unit_id=unit.entity_id,
                    member_id=member.member_id,
                    severity=injury,
                ),
            )
            if injury == InjuryState.KIA:
                kia_ids.append(member.member_id)
            else:
                wounded_victims.append((member, injury))

        wounded_member_ids = {m.member_id for m, _ in wounded_victims}
        has_organic_medic = any(
            m.role == CrewRole.MEDIC
            and m.is_effective()
            and m.member_id not in wounded_member_ids
            and not self.is_member_permanently_unavailable(
                m.member_id,
                unit_id=unit.entity_id,
            )
            for m in unit.personnel
        )

        admitted_records: list[CasualtyRecord] = []
        for member, injury in wounded_victims:
            rec_key = self._record_key(unit.entity_id, member.member_id)
            prior = self._casualties.get(rec_key)
            episode = 1
            if prior is not None:
                if prior.outcome != "RTD":
                    continue
                self._archived_casualties.append(copy.deepcopy(prior))
                episode = prior.episode + 1

            severity_int = int(injury)
            record = CasualtyRecord(
                unit_id=unit.entity_id,
                member_id=member.member_id,
                severity=severity_int,
                facility_id=None,
                triage_priority=_SEVERITY_TO_TRIAGE.get(
                    severity_int,
                    TriagePriority.EXPECTANT,
                ),
                status="AWAITING_EVACUATION",
                side=unit_side,
                unit_type=unit_type,
                origin_position=unit_pos,
                injury_time=self._sim_time,
                has_organic_medic=has_organic_medic,
                episode=episode,
            )
            self._casualties[rec_key] = record
            self._attempt_evacuation_dispatch(
                record,
                origin_pos=unit_pos,
                origin_facility_id=None,
                timestamp=timestamp,
                event_sink=pending_events,
            )
            admitted_records.append(record)

        for event in pending_events:
            bus.publish(event)

        return BattleCasualtyCommitResult(
            unit_id=unit.entity_id,
            kia_member_ids=tuple(kia_ids),
            wounded_records=tuple(admitted_records),
        )

    def _sample_battle_severity(self, p_kia: float) -> InjuryState:
        """Sample KIA vs WIA severity on ModuleId.LOGISTICS RNG (Bellamy 1984 / FM 4-02)."""
        roll = float(self._rng.random())
        if roll < p_kia:
            return InjuryState.KIA
        wia_u = (roll - p_kia) / max(1e-9, 1.0 - p_kia)
        if wia_u < 0.20:
            return InjuryState.CRITICAL
        if wia_u < 0.55:
            return InjuryState.SERIOUS_WOUND
        return InjuryState.MINOR_WOUND

    # ------------------------------------------------------------------
    # Evacuation routing, triage ordering, and Class VIII treatment
    # ------------------------------------------------------------------

    def _select_evacuation_route(
        self,
        *,
        side: str,
        origin_pos: Position,
        origin_facility_id: str | None,
        unit_type: str,
        severity: int,
        exclude_facility_ids: frozenset[str] = frozenset(),
    ) -> tuple[EvacuationRoute, EvacuationAsset, MedicalFacility, float] | None:
        """Select optimal reachable evacuation corridor deterministically."""
        candidates: list[tuple[int, int, float, str, str, EvacuationRoute, EvacuationAsset, MedicalFacility]] = []
        for route_id in sorted(self._evacuation_routes):
            route = self._evacuation_routes[route_id]
            if route.side != side or route.condition <= 0.0:
                continue
            if route.from_facility_id != origin_facility_id:
                continue
            if origin_facility_id is None and route.unit_types is not None:
                if unit_type not in route.unit_types:
                    continue
            if route.to_facility_id in exclude_facility_ids:
                continue
            dest = self._facilities.get(route.to_facility_id)
            if dest is None or dest.side != side or dest.condition <= 0.0:
                continue
            asset = self._evacuation_assets.get(route.asset_id)
            if asset is None or asset.side != side:
                continue
            dist_m = _position_dist_m(origin_pos, dest.position)
            if asset.max_range_m is not None and dist_m > asset.max_range_m + 1e-9:
                continue
            transit_hours = (
                asset.loading_delay_seconds / 3600.0
                + dist_m / (3600.0 * asset.speed_mps * route.condition)
            )
            full_penalty = 0 if dest.current_patients < dest.capacity else 1
            # For serious/critical casualties, prefer direct surgical care if
            # reachable within the Golden Hour; otherwise nearest operational MTF.
            golden_h = self._runtime_config.golden_hour_hours if self._runtime_config else 1.0
            surgical_priority = 0
            if severity >= 2:
                is_surgical = dest.facility_type >= MedicalFacilityType.FIELD_HOSPITAL
                if is_surgical and transit_hours <= golden_h:
                    surgical_priority = 0
                else:
                    surgical_priority = 1
            candidates.append((
                full_penalty,
                surgical_priority,
                transit_hours,
                dest.facility_id,
                route.route_id,
                route,
                asset,
                dest,
            ))

        if not candidates:
            return None
        candidates.sort(key=lambda entry: entry[:5])
        chosen = candidates[0]
        return chosen[5], chosen[6], chosen[7], chosen[2]

    def _has_operational_higher_echelon_route(self, facility: MedicalFacility) -> bool:
        for route_id in sorted(self._evacuation_routes):
            route = self._evacuation_routes[route_id]
            if (
                route.side == facility.side
                and route.from_facility_id == facility.facility_id
                and route.condition > 0.0
            ):
                dest = self._facilities.get(route.to_facility_id)
                asset = self._evacuation_assets.get(route.asset_id)
                if dest is None or asset is None or dest.condition <= 0.0:
                    continue
                if dest.facility_type > facility.facility_type:
                    dist_m = _position_dist_m(facility.position, dest.position)
                    if asset.max_range_m is None or dist_m <= asset.max_range_m + 1e-9:
                        return True
        return False

    def _attempt_evacuation_dispatch(
        self,
        record: CasualtyRecord,
        *,
        origin_pos: Position,
        origin_facility_id: str | None,
        timestamp: datetime | None,
        event_sink: list[Event],
        exclude_facility_ids: frozenset[str] = frozenset(),
    ) -> bool:
        """Board an available evacuation asset or hold in AWAITING_EVACUATION."""
        selection = self._select_evacuation_route(
            side=record.side,
            origin_pos=origin_pos,
            origin_facility_id=origin_facility_id,
            unit_type=record.unit_type,
            severity=record.severity,
            exclude_facility_ids=exclude_facility_ids,
        )
        if selection is None:
            record.status = "AWAITING_EVACUATION"
            record.evacuation_origin_facility_id = origin_facility_id
            record.evacuation_route_id = None
            record.evacuation_asset_id = None
            record.evacuation_target_facility_id = None
            record.evacuation_arrival_time = None
            if not record.evacuation_failed_reported:
                record.evacuation_failed_reported = True
                if timestamp is not None:
                    event_sink.append(
                        MedicalEvacuationFailedEvent(
                            timestamp=timestamp,
                            source=ModuleId.LOGISTICS,
                            unit_id=record.unit_id,
                            member_id=record.member_id,
                            origin_facility_id=origin_facility_id,
                            reason="no_operational_route",
                        ),
                    )
            return False

        route, asset, dest, transit_hours = selection
        record.evacuation_origin_facility_id = origin_facility_id
        record.evacuation_route_id = route.route_id
        record.evacuation_asset_id = asset.asset_id
        record.evacuation_target_facility_id = dest.facility_id

        if asset.in_transit_patients >= asset.patient_capacity:
            record.status = "AWAITING_EVACUATION"
            record.evacuation_arrival_time = None
            return False

        asset.in_transit_patients += 1
        record.status = "EVACUATING"
        record.evacuation_arrival_time = self._sim_time + transit_hours
        record.evacuation_failed_reported = False

        from_type = (
            int(self._facilities[origin_facility_id].facility_type)
            if origin_facility_id is not None and origin_facility_id in self._facilities
            else int(MedicalFacilityType.POINT_OF_INJURY)
        )
        if timestamp is not None:
            event_sink.append(
                CasualtyEvacuatedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=record.unit_id,
                    member_id=record.member_id,
                    from_facility_type=from_type,
                    to_facility_type=int(dest.facility_type),
                ),
            )
        return True

    def _active_in_treatment_count(self, facility_id: str) -> int:
        return sum(
            1
            for rec in self._casualties.values()
            if rec.outcome is None
            and rec.facility_id == facility_id
            and rec.status == "IN_TREATMENT"
        )

    def _queued_at_facility_count(self, facility_id: str) -> int:
        return sum(
            1
            for rec in self._casualties.values()
            if rec.outcome is None
            and rec.facility_id == facility_id
            and rec.status in ("AWAITING_TRIAGE", "AWAITING_TREATMENT", "AWAITING_SUPPLIES")
        )

    def _facility_utilization(self, facility: MedicalFacility) -> float:
        bed_util = facility.current_patients / max(facility.capacity, 1)
        if not self._runtime_owned:
            return bed_util
        staff = max(1, int(facility.staff_count if facility.staff_count is not None else facility.capacity))
        active = self._active_in_treatment_count(facility.facility_id)
        queued = self._queued_at_facility_count(facility.facility_id)
        staff_util = (active + queued) / staff
        return max(bed_util, staff_util)

    def _triage_sort_key(
        self,
        record: CasualtyRecord,
        *,
        facility: MedicalFacility | None = None,
    ) -> tuple[int, float, str, str]:
        """Priority order under configured triage policy."""
        policy = (
            TriagePolicy[self._runtime_config.triage_policy]
            if self._runtime_config is not None
            else TriagePolicy.STANDARD_NATO
        )
        priority_rank = int(record.triage_priority)
        if (
            policy is TriagePolicy.REVERSE_MASS_CASUALTY
            and facility is not None
            and self._facility_utilization(facility) > self._config.overwhelm_threshold
        ):
            # Reverse MASCAL triage: MINIMAL (0) > DELAYED (1) > IMMEDIATE (2) > EXPECTANT (3)
            reverse_map = {
                TriagePriority.MINIMAL: 0,
                TriagePriority.DELAYED: 1,
                TriagePriority.IMMEDIATE: 2,
                TriagePriority.EXPECTANT: 3,
            }
            priority_rank = reverse_map.get(record.triage_priority, 3)
        tie_time = (
            record.admission_time
            if record.admission_time is not None
            else record.injury_time
        )
        return (priority_rank, tie_time, record.unit_id, record.member_id)

    def _class_viii_required_for(self, severity: int, *, stabilization_only: bool = False) -> dict[str, float]:
        profile: ClassVIIIConsumptionProfileConfig = (
            self._runtime_config.class_viii_consumption
            if self._runtime_config is not None
            else ClassVIIIConsumptionProfileConfig()
        )
        if stabilization_only:
            return dict(profile.stabilization)
        if severity <= 1:
            return dict(profile.minor)
        if severity == 2:
            return dict(profile.serious)
        return dict(profile.critical)

    def _apply_unit_personnel_disposition(
        self,
        record: CasualtyRecord,
        *,
        units_by_id: Mapping[str, Any] | None,
    ) -> None:
        """Synchronize authoritative Unit.personnel on terminal RTD or DOW."""
        if not self._runtime_owned or units_by_id is None:
            return
        unit = units_by_id.get(record.unit_id)
        if unit is None:
            return
        if record.outcome == "DIED_OF_WOUNDS":
            for member in getattr(unit, "personnel", ()):
                if member.member_id == record.member_id:
                    member.injury = InjuryState.KIA
                    break
            return
        if record.outcome == "RTD":
            from stochastic_warfare.entities.base import UnitStatus

            if getattr(unit, "status", None) == UnitStatus.DESTROYED:
                return
            target_state = (
                InjuryState.HEALTHY
                if record.severity <= int(InjuryState.MINOR_WOUND)
                else InjuryState.MINOR_WOUND
            )
            if hasattr(unit, "restore_crew_member"):
                unit.restore_crew_member(record.member_id, to_state=target_state)

    def update(
        self,
        dt_hours: float,
        timestamp: datetime | None = None,
        *,
        units_by_id: Mapping[str, Any] | None = None,
        stockpile_manager: StockpileManager | None = None,
        elapsed_hours: float | None = None,
    ) -> list[CasualtyRecord]:
        """Process evacuation, triage, Class VIII treatment, and dispositions.

        Returns list of casualties reaching a terminal disposition this step.
        """
        if not self._runtime_owned:
            return self._update_legacy(dt_hours, timestamp)

        t0 = self._sim_time
        if elapsed_hours is not None:
            t1 = float(elapsed_hours)
            if t1 < t0:
                raise ValueError(
                    f"MedicalEngine elapsed_hours {t1} regressed below {t0}",
                )
        else:
            t1 = t0 + float(dt_hours)
        self._sim_time = t1

        assert self._runtime_config is not None
        rcfg = self._runtime_config
        stockpile = (
            stockpile_manager
            if stockpile_manager is not None
            else self._stockpile_manager
        )
        completed: list[CasualtyRecord] = []
        pending_events: list[Event] = []

        # 1. Pre-treatment Golden Hour deterioration hazard (all non-terminal, not IN_TREATMENT)
        pre_treatment_records = sorted(
            (
                rec
                for rec in self._casualties.values()
                if rec.outcome is None and rec.status in _PRE_TREATMENT_HAZARD_STATUSES
            ),
            key=lambda r: (int(r.triage_priority), r.injury_time, r.unit_id, r.member_id),
        )
        for record in pre_treatment_records:
            if record.severity <= 1:
                base_rate = rcfg.prehospital_dow_rate_minor_per_hour
            elif record.severity == 2:
                base_rate = rcfg.prehospital_dow_rate_serious_per_hour
            else:
                base_rate = rcfg.prehospital_dow_rate_critical_per_hour

            if record.status in ("AWAITING_TRIAGE", "AWAITING_TREATMENT", "AWAITING_SUPPLIES"):
                care_mult = rcfg.holding_stabilization_multiplier
            elif record.has_organic_medic or record.stabilized_at_role1:
                care_mult = rcfg.organic_medic_hazard_multiplier
            else:
                care_mult = 1.0

            p_dow = _compute_golden_hour_dow_probability(
                injury_time=record.injury_time,
                t0=t0,
                t1=t1,
                base_rate_per_hour=base_rate,
                golden_hour_hours=rcfg.golden_hour_hours,
                post_golden_hour_multiplier=rcfg.post_golden_hour_hazard_multiplier,
                care_multiplier=care_mult,
            )
            if p_dow > 0.0 and float(self._rng.random()) < p_dow:
                prior_stage = record.status
                self._commit_pre_treatment_dow(
                    record,
                    stage=prior_stage,
                    timestamp=timestamp,
                    units_by_id=units_by_id,
                    event_sink=pending_events,
                )
                completed.append(record)

        # 2. Complete evacuation arrivals
        arriving = sorted(
            (
                rec
                for rec in self._casualties.values()
                if rec.outcome is None
                and rec.status == "EVACUATING"
                and rec.evacuation_arrival_time is not None
                and self._sim_time >= rec.evacuation_arrival_time - 1e-12
            ),
            key=lambda r: (r.evacuation_arrival_time or 0.0, int(r.triage_priority), r.unit_id, r.member_id),
        )
        for record in arriving:
            if record.evacuation_asset_id and record.evacuation_asset_id in self._evacuation_assets:
                asset = self._evacuation_assets[record.evacuation_asset_id]
                asset.in_transit_patients = max(0, asset.in_transit_patients - 1)
            target_fid = record.evacuation_target_facility_id
            record.evacuation_route_id = None
            record.evacuation_asset_id = None
            record.evacuation_arrival_time = None

            dest = self._facilities.get(target_fid) if target_fid is not None else None
            if dest is not None and dest.condition > 0.0 and dest.current_patients < dest.capacity:
                self._admit_to_facility(
                    record,
                    dest,
                    timestamp=timestamp,
                    event_sink=pending_events,
                )
            elif dest is not None:
                # Try diversion to another reachable operational facility with free beds
                diversion = self._select_evacuation_route(
                    side=record.side,
                    origin_pos=dest.position,
                    origin_facility_id=record.evacuation_origin_facility_id,
                    unit_type=record.unit_type,
                    severity=record.severity,
                    exclude_facility_ids=frozenset({dest.facility_id}),
                )
                if diversion is not None and diversion[2].current_patients < diversion[2].capacity:
                    self._attempt_evacuation_dispatch(
                        record,
                        origin_pos=dest.position,
                        origin_facility_id=record.evacuation_origin_facility_id,
                        timestamp=timestamp,
                        event_sink=pending_events,
                        exclude_facility_ids=frozenset({dest.facility_id}),
                    )
                else:
                    record.status = "AWAITING_BED"
                    record.facility_id = None
                    record.evacuation_target_facility_id = dest.facility_id
                    if not record.overflow_reported:
                        record.overflow_reported = True
                        if timestamp is not None:
                            pending_events.append(
                                MedicalCapacityOverflowEvent(
                                    timestamp=timestamp,
                                    source=ModuleId.LOGISTICS,
                                    unit_id=record.unit_id,
                                    member_id=record.member_id,
                                    facility_id=dest.facility_id,
                                    current_patients=dest.current_patients,
                                    capacity=dest.capacity,
                                ),
                            )
            else:
                record.status = "AWAITING_EVACUATION"
                record.evacuation_target_facility_id = None

        # 3. Dispatch waiting evacuation casualties when asset slots free up
        awaiting_evac = sorted(
            (
                rec
                for rec in self._casualties.values()
                if rec.outcome is None and rec.status == "AWAITING_EVACUATION"
            ),
            key=lambda r: (int(r.triage_priority), r.injury_time, r.unit_id, r.member_id),
        )
        for record in awaiting_evac:
            if (
                record.evacuation_origin_facility_id is not None
                and record.evacuation_origin_facility_id in self._facilities
            ):
                origin_pos = self._facilities[record.evacuation_origin_facility_id].position
            elif record.origin_position is not None:
                origin_pos = record.origin_position
            elif units_by_id is not None and record.unit_id in units_by_id:
                u = units_by_id[record.unit_id]
                origin_pos = Position(
                    float(u.position.easting),
                    float(u.position.northing),
                    float(u.position.altitude),
                )
            else:
                origin_pos = Position(0.0, 0.0, 0.0)
            self._attempt_evacuation_dispatch(
                record,
                origin_pos=origin_pos,
                origin_facility_id=record.evacuation_origin_facility_id,
                timestamp=timestamp,
                event_sink=pending_events,
            )

        # 4. Admit AWAITING_BED overflow casualties when beds open
        for fid in sorted(self._facilities):
            facility = self._facilities[fid]
            if facility.condition <= 0.0 or facility.current_patients >= facility.capacity:
                continue
            waiting_for_bed = sorted(
                (
                    rec
                    for rec in self._casualties.values()
                    if rec.outcome is None
                    and rec.status == "AWAITING_BED"
                    and rec.evacuation_target_facility_id == fid
                ),
                key=lambda r: self._triage_sort_key(r, facility=facility),
            )
            for record in waiting_for_bed:
                if facility.current_patients >= facility.capacity:
                    break
                self._admit_to_facility(
                    record,
                    facility,
                    timestamp=timestamp,
                    event_sink=pending_events,
                )

        # 5. Complete triage & trigger Role 1 -> Role 2/3 onward evacuation for serious/critical
        triaging = sorted(
            (
                rec
                for rec in self._casualties.values()
                if rec.outcome is None
                and rec.status == "AWAITING_TRIAGE"
                and rec.facility_id is not None
                and (
                    rec.triage_ready_time is None
                    or self._sim_time >= rec.triage_ready_time - 1e-12
                )
            ),
            key=lambda r: (
                int(r.triage_priority),
                r.admission_time if r.admission_time is not None else r.injury_time,
                r.unit_id,
                r.member_id,
            ),
        )
        for record in triaging:
            facility = self._facilities.get(record.facility_id or "")
            if facility is None or facility.condition <= 0.0:
                continue
            if (
                facility.facility_type == MedicalFacilityType.AID_STATION
                and record.severity >= 2
                and self._has_operational_higher_echelon_route(facility)
            ):
                # Consume Role 1 stabilization Class VIII if stocked, then evacuate onward
                stab_items = self._class_viii_required_for(
                    record.severity,
                    stabilization_only=True,
                )
                if stockpile is not None and facility.supply_depot_id is not None:
                    shortfalls = stockpile.consume_depot_class_viii(
                        facility.supply_depot_id,
                        stab_items,
                        side=facility.side,
                        timestamp=timestamp,
                        event_sink=pending_events,
                    )
                    if not shortfalls:
                        record.stabilized_at_role1 = True
                        for item_id, qty in stab_items.items():
                            record.class_viii_consumed[item_id] = (
                                record.class_viii_consumed.get(item_id, 0.0) + qty
                            )
                    elif not record.supply_shortage_reported:
                        record.supply_shortage_reported = True
                        if timestamp is not None:
                            pending_events.append(
                                MedicalSupplyShortageEvent(
                                    timestamp=timestamp,
                                    source=ModuleId.LOGISTICS,
                                    unit_id=record.unit_id,
                                    member_id=record.member_id,
                                    facility_id=facility.facility_id,
                                    depot_id=facility.supply_depot_id,
                                    missing_items=",".join(sorted(shortfalls)),
                                ),
                            )
                # Release Role 1 bed and dispatch onward to Role 2/3
                facility.current_patients = max(0, facility.current_patients - 1)
                origin_fid = facility.facility_id
                record.facility_id = None
                record.triage_ready_time = None
                self._attempt_evacuation_dispatch(
                    record,
                    origin_pos=facility.position,
                    origin_facility_id=origin_fid,
                    timestamp=timestamp,
                    event_sink=pending_events,
                )
            else:
                record.status = "AWAITING_TREATMENT"

        # 6. Start treatment per facility subject to M/M/c staff_count AND atomic Class VIII stock
        for fid in sorted(self._facilities):
            facility = self._facilities[fid]
            if facility.condition <= 0.0:
                continue
            staff_limit = max(
                1,
                int(facility.staff_count if facility.staff_count is not None else facility.capacity),
            )
            active_count = self._active_in_treatment_count(fid)
            if active_count >= staff_limit:
                continue
            ready_queue = sorted(
                (
                    rec
                    for rec in self._casualties.values()
                    if rec.outcome is None
                    and rec.facility_id == fid
                    and rec.status in ("AWAITING_TREATMENT", "AWAITING_SUPPLIES")
                ),
                key=lambda r: self._triage_sort_key(r, facility=facility),
            )
            for record in ready_queue:
                if active_count >= staff_limit:
                    break
                required_items = self._class_viii_required_for(record.severity)
                if stockpile is None or facility.supply_depot_id is None:
                    shortfalls: dict[str, float] = dict(required_items)
                else:
                    shortfalls = stockpile.consume_depot_class_viii(
                        facility.supply_depot_id,
                        required_items,
                        side=facility.side,
                        timestamp=timestamp,
                        event_sink=pending_events,
                    )
                if shortfalls:
                    record.status = "AWAITING_SUPPLIES"
                    if not record.supply_shortage_reported:
                        record.supply_shortage_reported = True
                        if timestamp is not None:
                            pending_events.append(
                                MedicalSupplyShortageEvent(
                                    timestamp=timestamp,
                                    source=ModuleId.LOGISTICS,
                                    unit_id=record.unit_id,
                                    member_id=record.member_id,
                                    facility_id=facility.facility_id,
                                    depot_id=facility.supply_depot_id or "",
                                    missing_items=",".join(sorted(shortfalls)),
                                ),
                            )
                    continue

                for item_id, qty in required_items.items():
                    record.class_viii_consumed[item_id] = (
                        record.class_viii_consumed.get(item_id, 0.0) + qty
                    )
                record.supply_shortage_reported = False
                record.status = "IN_TREATMENT"
                record.treatment_start = self._sim_time
                active_count += 1
                treatment_time = self._get_treatment_time(record, facility=facility)
                if self._facility_utilization(facility) > self._config.overwhelm_threshold:
                    treatment_time *= self._config.overwhelm_time_multiplier
                record.estimated_completion = self._sim_time + treatment_time

        # 7. Complete due treatments (release capacity & commit personnel BEFORE publishing)
        due_treatments = sorted(
            (
                rec
                for rec in self._casualties.values()
                if rec.outcome is None
                and rec.status == "IN_TREATMENT"
                and rec.estimated_completion is not None
                and self._sim_time >= rec.estimated_completion - 1e-12
            ),
            key=lambda r: (r.estimated_completion or 0.0, int(r.triage_priority), r.unit_id, r.member_id),
        )
        for record in due_treatments:
            self._resolve_outcome(
                record,
                timestamp,
                units_by_id=units_by_id,
                event_sink=pending_events,
            )
            completed.append(record)

        # Publish all committed events strictly after state commits (Wave 0 invariant)
        for event in pending_events:
            self._event_bus.publish(event)

        return completed

    def _admit_to_facility(
        self,
        record: CasualtyRecord,
        facility: MedicalFacility,
        *,
        timestamp: datetime | None,
        event_sink: list[Event],
    ) -> None:
        facility.current_patients += 1
        record.facility_id = facility.facility_id
        record.evacuation_origin_facility_id = None
        record.evacuation_target_facility_id = None
        record.status = "AWAITING_TRIAGE"
        record.admission_time = self._sim_time
        record.triage_ready_time = self._sim_time + self._config.triage_time_hours
        record.overflow_reported = False
        if timestamp is not None:
            event_sink.append(
                CasualtyAdmittedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=record.unit_id,
                    member_id=record.member_id,
                    facility_id=facility.facility_id,
                    facility_type=int(facility.facility_type),
                    triage_priority=int(record.triage_priority),
                    severity=int(record.severity),
                ),
            )

    def _commit_pre_treatment_dow(
        self,
        record: CasualtyRecord,
        *,
        stage: str,
        timestamp: datetime | None,
        units_by_id: Mapping[str, Any] | None,
        event_sink: list[Event],
    ) -> None:
        facility_id = record.facility_id
        if stage == "EVACUATING" and record.evacuation_asset_id in self._evacuation_assets:
            asset = self._evacuation_assets[record.evacuation_asset_id]
            asset.in_transit_patients = max(0, asset.in_transit_patients - 1)
        if stage in _ADMITTED_BED_STATUSES and facility_id in self._facilities:
            fac = self._facilities[facility_id]
            fac.current_patients = max(0, fac.current_patients - 1)

        record.outcome = "DIED_OF_WOUNDS"
        record.status = "DIED_OF_WOUNDS"
        record.evacuation_route_id = None
        record.evacuation_asset_id = None
        record.evacuation_arrival_time = None
        self._apply_unit_personnel_disposition(record, units_by_id=units_by_id)

        cause_map = {
            "AWAITING_EVACUATION": "evacuation_delay",
            "EVACUATING": "en_route_deterioration",
            "AWAITING_BED": "capacity_overflow_delay",
            "AWAITING_TRIAGE": "triage_wait_deterioration",
            "AWAITING_TREATMENT": "staff_queue_delay",
            "AWAITING_SUPPLIES": "class_viii_shortage",
        }
        if timestamp is not None:
            event_sink.append(
                CasualtyDiedOfWoundsEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=record.unit_id,
                    member_id=record.member_id,
                    facility_id=facility_id,
                    stage=stage,
                    cause=cause_map.get(stage, "pre_treatment_deterioration"),
                ),
            )

    def _update_legacy(
        self,
        dt_hours: float,
        timestamp: datetime | None = None,
    ) -> list[CasualtyRecord]:
        """Legacy/manual medical progression preserved for non-runtime-owned callers."""
        self._sim_time += dt_hours
        cfg = self._config
        completed: list[CasualtyRecord] = []

        sorted_casualties = sorted(
            self._casualties.values(),
            key=lambda c: (c.triage_priority, c.member_id),
        )

        for record in sorted_casualties:
            if record.outcome is not None:
                continue

            if record.status == "AWAITING_TRIAGE" and record.facility_id:
                record.status = "IN_TREATMENT"
                record.treatment_start = self._sim_time
                treatment_time = self._get_treatment_time(record)
                facility = self._facilities.get(record.facility_id)
                if facility:
                    utilization = facility.current_patients / max(facility.capacity, 1)
                    if utilization > cfg.overwhelm_threshold:
                        treatment_time *= cfg.overwhelm_time_multiplier
                record.estimated_completion = self._sim_time + treatment_time

            if (
                record.status == "IN_TREATMENT"
                and record.estimated_completion is not None
                and self._sim_time >= record.estimated_completion
            ):
                self._resolve_outcome(record, timestamp)
                completed.append(record)

        return completed

    def _get_treatment_time(
        self,
        record: CasualtyRecord,
        *,
        facility: MedicalFacility | None = None,
    ) -> float:
        """Return treatment time based on severity, EraRuntimeContract, and facility catalog."""
        cfg = self._config
        if record.severity <= 1:
            era_mean = cfg.treatment_hours_minor
            default_mean = _DEFAULT_MEDICAL_CONFIG.treatment_hours_minor
            fac_mean = facility.treatment_hours_minor if facility is not None else None
        elif record.severity == 2:
            era_mean = cfg.treatment_hours_serious
            default_mean = _DEFAULT_MEDICAL_CONFIG.treatment_hours_serious
            fac_mean = facility.treatment_hours_serious if facility is not None else None
        else:
            era_mean = cfg.treatment_hours_critical
            default_mean = _DEFAULT_MEDICAL_CONFIG.treatment_hours_critical
            fac_mean = facility.treatment_hours_critical if facility is not None else None

        if self._runtime_owned and fac_mean is not None:
            mean = fac_mean * (era_mean / default_mean)
        else:
            mean = era_mean

        k = cfg.erlang_shape_k
        if k > 1:
            # Gamma(k, mean/k) has mean = mean, variance = mean^2 / k
            return float(self._rng.gamma(k, mean / k))
        return mean

    def _resolve_outcome(
        self,
        record: CasualtyRecord,
        timestamp: datetime | None,
        *,
        units_by_id: Mapping[str, Any] | None = None,
        event_sink: list[Event] | None = None,
    ) -> None:
        """Determine treatment outcome (RTD, permanent loss, DOW) and release capacity first."""
        cfg = self._config
        rcfg = self._runtime_config
        if record.severity <= 1:
            rtd_prob = cfg.rtd_probability_minor
        elif record.severity == 2:
            rtd_prob = cfg.rtd_probability_serious
        else:
            rtd_prob = cfg.rtd_probability_critical

        facility = self._facilities.get(record.facility_id) if record.facility_id else None
        is_overwhelmed = False
        if facility:
            utilization = self._facility_utilization(facility)
            if utilization > cfg.overwhelm_threshold:
                is_overwhelmed = True
                rtd_prob *= cfg.overwhelm_rtd_penalty

        non_surgical_role1 = (
            self._runtime_owned
            and facility is not None
            and facility.facility_type == MedicalFacilityType.AID_STATION
            and record.severity >= 2
        )
        if non_surgical_role1 and rcfg is not None:
            rtd_prob *= rcfg.role1_non_surgical_rtd_multiplier

        if float(self._rng.random()) < rtd_prob:
            record.outcome = "RTD"
        else:
            if not self._runtime_owned:
                if record.severity >= 3 and float(self._rng.random()) < 0.3:
                    record.outcome = "DIED_OF_WOUNDS"
                else:
                    record.outcome = "PERMANENT_LOSS"
            else:
                assert rcfg is not None
                if record.severity >= 3:
                    dow_prob = (
                        rcfg.role1_non_surgical_dow_probability
                        if non_surgical_role1
                        else rcfg.dow_probability_critical_treated
                    )
                elif record.severity == 2:
                    dow_prob = rcfg.dow_probability_serious_treated
                    if non_surgical_role1:
                        dow_prob = min(0.95, dow_prob * 2.0)
                else:
                    dow_prob = 0.0
                if is_overwhelmed and dow_prob > 0.0:
                    dow_prob = min(0.95, dow_prob * 1.5)
                if dow_prob > 0.0 and float(self._rng.random()) < dow_prob:
                    record.outcome = "DIED_OF_WOUNDS"
                else:
                    record.outcome = "PERMANENT_LOSS"

        # Release facility bed & commit authoritative personnel BEFORE event publication
        record.status = "TREATED"
        if facility is not None:
            facility.current_patients = max(0, facility.current_patients - 1)
        self._apply_unit_personnel_disposition(record, units_by_id=units_by_id)

        if timestamp is not None:
            events: list[Event] = []
            if record.outcome == "RTD":
                events.append(
                    ReturnToDutyEvent(
                        timestamp=timestamp,
                        source=ModuleId.LOGISTICS,
                        unit_id=record.unit_id,
                        member_id=record.member_id,
                    ),
                )
            elif record.outcome == "DIED_OF_WOUNDS" and self._runtime_owned:
                events.append(
                    CasualtyDiedOfWoundsEvent(
                        timestamp=timestamp,
                        source=ModuleId.LOGISTICS,
                        unit_id=record.unit_id,
                        member_id=record.member_id,
                        facility_id=record.facility_id,
                        stage="IN_TREATMENT",
                        cause="treatment_failure",
                    ),
                )
            events.append(
                CasualtyTreatedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    unit_id=record.unit_id,
                    member_id=record.member_id,
                    outcome=record.outcome,
                ),
            )
            if event_sink is not None:
                event_sink.extend(events)
            else:
                for event in events:
                    self._event_bus.publish(event)

    def get_casualty(
        self,
        member_id: str,
        *,
        unit_id: str | None = None,
    ) -> CasualtyRecord:
        """Return a casualty record; raises ``KeyError`` if not found."""
        if unit_id is not None:
            return self._casualties[self._record_key(unit_id, member_id)]
        if member_id in self._casualties:
            return self._casualties[member_id]
        matches = [
            rec for rec in self._casualties.values() if rec.member_id == member_id
        ]
        if len(matches) == 1:
            return matches[0]
        raise KeyError(member_id)

    def all_casualties(self) -> list[CasualtyRecord]:
        """Return active/latest casualties in deterministic key order."""
        return [self._casualties[key] for key in sorted(self._casualties)]

    def archived_casualties(self) -> list[CasualtyRecord]:
        """Return archived prior episodes (from re-injured RTD crew)."""
        return list(self._archived_casualties)

    def pending_casualties(self) -> int:
        """Return count of casualties awaiting or in treatment/evacuation."""
        return sum(1 for c in self._casualties.values() if c.outcome is None)

    # ------------------------------------------------------------------
    # State protocol (TYPED_ATOMIC inside v119)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        """Serialize complete mutable state deterministically for v119 checkpoints."""
        if not self._runtime_owned:
            return {
                "sim_time": float(self._sim_time),
                "facilities": {
                    fid: {
                        "facility_id": f.facility_id,
                        "facility_type": int(f.facility_type),
                        "position": [
                            float(f.position.easting),
                            float(f.position.northing),
                            float(f.position.altitude),
                        ],
                        "capacity": int(f.capacity),
                        "current_patients": int(f.current_patients),
                        "side": f.side,
                    }
                    for fid in sorted(self._facilities)
                    for f in (self._facilities[fid],)
                },
                "casualties": {
                    mid: _serialize_casualty(self._casualties[mid], include_extended=False)
                    for mid in sorted(self._casualties)
                },
            }

        return {
            "schema_version": _MEDICAL_CHECKPOINT_SCHEMA_VERSION,
            "runtime_owned": True,
            "configuration_fingerprint": self._configuration_fingerprint,
            "sim_time": float(self._sim_time),
            "facilities": {
                fid: _serialize_facility(self._facilities[fid])
                for fid in sorted(self._facilities)
            },
            "evacuation_assets": {
                aid: _serialize_asset(self._evacuation_assets[aid])
                for aid in sorted(self._evacuation_assets)
            },
            "evacuation_routes": {
                rid: _serialize_route(self._evacuation_routes[rid])
                for rid in sorted(self._evacuation_routes)
            },
            "casualties": {
                mid: _serialize_casualty(self._casualties[mid], include_extended=True)
                for mid in sorted(self._casualties)
            },
            "archived_casualties": [
                _serialize_casualty(rec, include_extended=True)
                for rec in self._archived_casualties
            ],
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Any] | None = None,
        expected_elapsed_s: float | None = None,
        expected_depot_sides: Mapping[str, str] | None = None,
    ) -> MedicalEngineStatePlan:
        """Validate and stage checkpoint state atomically without mutating live state."""
        if not isinstance(state, Mapping):
            raise ValueError("MedicalEngine checkpoint state must be a mapping")

        if self._runtime_owned:
            return self._stage_runtime_owned_state(
                state,
                expected_units=expected_units,
                expected_elapsed_s=expected_elapsed_s,
                expected_depot_sides=expected_depot_sides,
            )
        return self._stage_legacy_state(state)

    def _stage_legacy_state(self, state: Mapping[str, Any]) -> MedicalEngineStatePlan:
        if state.get("runtime_owned") is True:
            raise ValueError(
                "Checkpoint contains runtime_owned medical state for a medical-disabled runtime",
            )
        expected_keys = {"sim_time", "facilities", "casualties"}
        if set(state) != expected_keys:
            raise ValueError(
                f"Legacy MedicalEngine checkpoint key topology differs: {sorted(state)!r}",
            )
        sim_time = _require_finite_float(state["sim_time"], "medical.sim_time", min_value=0.0)
        raw_facilities = state["facilities"]
        raw_casualties = state["casualties"]
        if not isinstance(raw_facilities, Mapping):
            raise ValueError("medical.facilities must be a mapping")
        if not isinstance(raw_casualties, Mapping):
            raise ValueError("medical.casualties must be a mapping")

        staged_facilities: list[tuple[str, MedicalFacility]] = []
        facility_keys = {
            "facility_id",
            "facility_type",
            "position",
            "capacity",
            "current_patients",
            "side",
        }
        for fid in sorted(raw_facilities):
            _require_nonempty_str(fid, "medical.facility key")
            fd = raw_facilities[fid]
            if not isinstance(fd, Mapping) or set(fd) != facility_keys:
                raise ValueError(f"medical.facilities[{fid!r}] has invalid key topology")
            if fd["facility_id"] != fid:
                raise ValueError(f"medical.facilities[{fid!r}] facility_id mismatch")
            ftype_int = _require_strict_int(fd["facility_type"], f"facility {fid} facility_type")
            try:
                ftype = MedicalFacilityType(ftype_int)
            except ValueError as exc:
                raise ValueError(f"facility {fid} has unknown facility_type {ftype_int}") from exc
            pos = _require_position(fd["position"], f"facility {fid} position")
            cap = _require_strict_int(fd["capacity"], f"facility {fid} capacity", min_value=1)
            cur = _require_strict_int(
                fd["current_patients"],
                f"facility {fid} current_patients",
                min_value=0,
            )
            side = _require_nonempty_str(fd["side"], f"facility {fid} side")
            staged_facilities.append((
                fid,
                MedicalFacility(
                    facility_id=fid,
                    facility_type=ftype,
                    position=pos,
                    capacity=cap,
                    current_patients=cur,
                    side=side,
                ),
            ))

        staged_casualties: list[tuple[str, CasualtyRecord]] = []
        casualty_keys = {
            "unit_id",
            "member_id",
            "severity",
            "facility_id",
            "triage_priority",
            "treatment_start",
            "estimated_completion",
            "outcome",
            "status",
        }
        for mid in sorted(raw_casualties):
            _require_nonempty_str(mid, "medical.casualties key")
            cd = raw_casualties[mid]
            if not isinstance(cd, Mapping) or set(cd) != casualty_keys:
                raise ValueError(f"medical.casualties[{mid!r}] has invalid key topology")
            if cd["member_id"] != mid:
                raise ValueError(f"medical.casualties[{mid!r}] member_id mismatch")
            uid = _require_nonempty_str(cd["unit_id"], f"casualty {mid} unit_id")
            sev = _require_strict_int(cd["severity"], f"casualty {mid} severity", min_value=0)
            fac_id = cd["facility_id"]
            if fac_id is not None:
                _require_nonempty_str(fac_id, f"casualty {mid} facility_id")
            tp_int = _require_strict_int(cd["triage_priority"], f"casualty {mid} triage_priority")
            try:
                triage = TriagePriority(tp_int)
            except ValueError as exc:
                raise ValueError(f"casualty {mid} has invalid triage_priority {tp_int}") from exc
            t_start = (
                None
                if cd["treatment_start"] is None
                else _require_finite_float(cd["treatment_start"], f"casualty {mid} treatment_start", min_value=0.0)
            )
            est_comp = (
                None
                if cd["estimated_completion"] is None
                else _require_finite_float(cd["estimated_completion"], f"casualty {mid} estimated_completion", min_value=0.0)
            )
            outcome = cd["outcome"]
            if outcome is not None and outcome not in _VALID_OUTCOMES:
                raise ValueError(f"casualty {mid} has invalid outcome {outcome!r}")
            status = cd["status"]
            if status not in _VALID_CASUALTY_STATUSES:
                raise ValueError(f"casualty {mid} has invalid status {status!r}")
            staged_casualties.append((
                mid,
                CasualtyRecord(
                    unit_id=uid,
                    member_id=mid,
                    severity=sev,
                    facility_id=fac_id,
                    triage_priority=triage,
                    treatment_start=t_start,
                    estimated_completion=est_comp,
                    outcome=outcome,
                    status=status,
                ),
            ))

        plan_payload = {
            "runtime_owned": False,
            "sim_time": sim_time,
            "facilities": {fid: _serialize_facility(f) for fid, f in staged_facilities},
            "casualties": {
                mid: _serialize_casualty(c, include_extended=False)
                for mid, c in staged_casualties
            },
        }
        return MedicalEngineStatePlan(
            owner_id=id(self),
            fingerprint=_canonical_sha256(plan_payload),
            sim_time=sim_time,
            facilities=tuple(staged_facilities),
            evacuation_assets=(),
            evacuation_routes=(),
            casualties=tuple(staged_casualties),
            archived_casualties=(),
        )

    def _stage_runtime_owned_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Any] | None,
        expected_elapsed_s: float | None,
        expected_depot_sides: Mapping[str, str] | None,
    ) -> MedicalEngineStatePlan:
        expected_top_keys = {
            "schema_version",
            "runtime_owned",
            "configuration_fingerprint",
            "sim_time",
            "facilities",
            "evacuation_assets",
            "evacuation_routes",
            "casualties",
            "archived_casualties",
        }
        if set(state) != expected_top_keys:
            raise ValueError(
                f"MedicalEngine checkpoint key topology differs: "
                f"missing={sorted(expected_top_keys - set(state))!r}, "
                f"extra={sorted(set(state) - expected_top_keys)!r}",
            )
        schema_ver = _require_strict_int(state["schema_version"], "medical.schema_version")
        if schema_ver != _MEDICAL_CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported MedicalEngine schema_version {schema_ver}; "
                f"expected {_MEDICAL_CHECKPOINT_SCHEMA_VERSION}",
            )
        if state["runtime_owned"] is not True:
            raise ValueError(
                "Checkpoint medical_engine is not runtime_owned for an enabled medical scenario",
            )
        if state["configuration_fingerprint"] != self._configuration_fingerprint:
            raise ValueError(
                "Checkpoint medical_engine configuration_fingerprint disagrees "
                "with live medical topology",
            )
        sim_time = _require_finite_float(state["sim_time"], "medical.sim_time", min_value=0.0)
        if expected_elapsed_s is not None:
            expected_hours = float(expected_elapsed_s) / 3600.0
            tol = max(1e-9, abs(expected_hours) * 1e-9)
            if abs(sim_time - expected_hours) > tol:
                raise ValueError(
                    f"Checkpoint medical_engine sim_time ({sim_time}) disagrees "
                    f"with SimulationClock elapsed hours ({expected_hours})",
                )

        # 1. Validate facilities against declared topology
        raw_facilities = state["facilities"]
        if not isinstance(raw_facilities, Mapping):
            raise ValueError("medical.facilities must be a mapping")
        if set(raw_facilities) != set(self._configured_facility_contracts):
            raise ValueError("Checkpoint medical facilities topology differs from scenario declaration")

        facility_keys = {
            "facility_id",
            "facility_type",
            "position",
            "capacity",
            "current_patients",
            "side",
            "staff_count",
            "supply_depot_id",
            "condition",
            "treatment_hours_minor",
            "treatment_hours_serious",
            "treatment_hours_critical",
        }
        staged_facilities_map: dict[str, MedicalFacility] = {}
        for fid in sorted(raw_facilities):
            fd = raw_facilities[fid]
            if not isinstance(fd, Mapping) or set(fd) != facility_keys:
                raise ValueError(f"Checkpoint medical facility {fid!r} has invalid keys")
            contract = self._configured_facility_contracts[fid]
            pos = _require_position(fd["position"], f"facility {fid} position")
            cap = _require_strict_int(fd["capacity"], f"facility {fid} capacity", min_value=1)
            cur = _require_strict_int(
                fd["current_patients"],
                f"facility {fid} current_patients",
                min_value=0,
                max_value=cap,
            )
            staff = _require_strict_int(
                fd["staff_count"],
                f"facility {fid} staff_count",
                min_value=1,
                max_value=cap,
            )
            cond = _require_finite_float(fd["condition"], f"facility {fid} condition", min_value=0.0, max_value=1.0)
            ftype_int = _require_strict_int(fd["facility_type"], f"facility {fid} facility_type")
            t_minor = _require_finite_float(fd["treatment_hours_minor"], f"facility {fid} treatment_hours_minor", min_value=1e-9)
            t_serious = _require_finite_float(fd["treatment_hours_serious"], f"facility {fid} treatment_hours_serious", min_value=1e-9)
            t_critical = _require_finite_float(fd["treatment_hours_critical"], f"facility {fid} treatment_hours_critical", min_value=1e-9)
            if (
                fd["facility_id"] != contract["facility_id"]
                or ftype_int != contract["facility_type"]
                or [pos.easting, pos.northing, pos.altitude] != contract["position"]
                or cap != contract["capacity"]
                or fd["side"] != contract["side"]
                or staff != contract["staff_count"]
                or fd["supply_depot_id"] != contract["supply_depot_id"]
                or t_minor != contract["treatment_hours_minor"]
                or t_serious != contract["treatment_hours_serious"]
                or t_critical != contract["treatment_hours_critical"]
            ):
                raise ValueError(f"Checkpoint medical facility {fid!r} diverges from scenario declaration")
            depot_id = contract["supply_depot_id"]
            if expected_depot_sides is not None:
                if depot_id not in expected_depot_sides:
                    raise ValueError(
                        f"Medical facility {fid!r} references missing stockpile depot {depot_id!r}",
                    )
                if expected_depot_sides[depot_id] != contract["side"]:
                    raise ValueError(
                        f"Medical facility {fid!r} depot {depot_id!r} side mismatch",
                    )
            staged_facilities_map[fid] = MedicalFacility(
                facility_id=fid,
                facility_type=MedicalFacilityType(ftype_int),
                position=pos,
                capacity=cap,
                current_patients=cur,
                side=contract["side"],
                staff_count=staff,
                supply_depot_id=depot_id,
                condition=cond,
                treatment_hours_minor=t_minor,
                treatment_hours_serious=t_serious,
                treatment_hours_critical=t_critical,
            )

        # 2. Validate evacuation assets against declared topology
        raw_assets = state["evacuation_assets"]
        if not isinstance(raw_assets, Mapping):
            raise ValueError("medical.evacuation_assets must be a mapping")
        if set(raw_assets) != set(self._configured_asset_contracts):
            raise ValueError("Checkpoint evacuation_assets topology differs from scenario declaration")
        asset_keys = {
            "asset_id",
            "side",
            "mode",
            "speed_mps",
            "patient_capacity",
            "loading_delay_seconds",
            "max_range_m",
            "in_transit_patients",
        }
        staged_assets_map: dict[str, EvacuationAsset] = {}
        for aid in sorted(raw_assets):
            ad = raw_assets[aid]
            if not isinstance(ad, Mapping) or set(ad) != asset_keys:
                raise ValueError(f"Checkpoint evacuation asset {aid!r} has invalid keys")
            contract = self._configured_asset_contracts[aid]
            speed = _require_finite_float(ad["speed_mps"], f"asset {aid} speed_mps", min_value=1e-9)
            pcap = _require_strict_int(ad["patient_capacity"], f"asset {aid} patient_capacity", min_value=1)
            delay = _require_finite_float(ad["loading_delay_seconds"], f"asset {aid} loading_delay_seconds", min_value=0.0)
            max_r = (
                None
                if ad["max_range_m"] is None
                else _require_finite_float(ad["max_range_m"], f"asset {aid} max_range_m", min_value=1e-9)
            )
            in_transit = _require_strict_int(
                ad["in_transit_patients"],
                f"asset {aid} in_transit_patients",
                min_value=0,
                max_value=pcap,
            )
            if (
                ad["asset_id"] != contract["asset_id"]
                or ad["side"] != contract["side"]
                or ad["mode"] != contract["mode"]
                or speed != contract["speed_mps"]
                or pcap != contract["patient_capacity"]
                or delay != contract["loading_delay_seconds"]
                or max_r != contract["max_range_m"]
            ):
                raise ValueError(f"Checkpoint evacuation asset {aid!r} diverges from scenario declaration")
            staged_assets_map[aid] = EvacuationAsset(
                asset_id=aid,
                side=contract["side"],
                mode=EvacuationMode[contract["mode"]],
                speed_mps=speed,
                patient_capacity=pcap,
                loading_delay_seconds=delay,
                max_range_m=max_r,
                in_transit_patients=in_transit,
            )

        # 3. Validate evacuation routes against declared topology
        raw_routes = state["evacuation_routes"]
        if not isinstance(raw_routes, Mapping):
            raise ValueError("medical.evacuation_routes must be a mapping")
        if set(raw_routes) != set(self._configured_route_contracts):
            raise ValueError("Checkpoint evacuation_routes topology differs from scenario declaration")
        route_keys = {
            "route_id",
            "side",
            "asset_id",
            "to_facility_id",
            "from_facility_id",
            "unit_types",
            "condition",
        }
        staged_routes_map: dict[str, EvacuationRoute] = {}
        for rid in sorted(raw_routes):
            rd = raw_routes[rid]
            if not isinstance(rd, Mapping) or set(rd) != route_keys:
                raise ValueError(f"Checkpoint evacuation route {rid!r} has invalid keys")
            contract = self._configured_route_contracts[rid]
            cond = _require_finite_float(rd["condition"], f"route {rid} condition", min_value=0.0, max_value=1.0)
            if (
                rd["route_id"] != contract["route_id"]
                or rd["side"] != contract["side"]
                or rd["asset_id"] != contract["asset_id"]
                or rd["to_facility_id"] != contract["to_facility_id"]
                or rd["from_facility_id"] != contract["from_facility_id"]
                or rd["unit_types"] != contract["unit_types"]
            ):
                raise ValueError(f"Checkpoint evacuation route {rid!r} diverges from scenario declaration")
            staged_routes_map[rid] = EvacuationRoute(
                route_id=rid,
                side=contract["side"],
                asset_id=contract["asset_id"],
                to_facility_id=contract["to_facility_id"],
                from_facility_id=contract["from_facility_id"],
                unit_types=(
                    None
                    if contract["unit_types"] is None
                    else tuple(contract["unit_types"])
                ),
                condition=cond,
            )

        # 4. Validate casualties, occupancy/staff/transit conservation, and split-brain Unit.personnel
        raw_casualties = state["casualties"]
        if not isinstance(raw_casualties, Mapping):
            raise ValueError("medical.casualties must be a mapping")
        raw_archived = state["archived_casualties"]
        if not isinstance(raw_archived, list):
            raise ValueError("medical.archived_casualties must be a list")

        staged_casualties: list[tuple[str, CasualtyRecord]] = []
        observed_facility_patients: dict[str, int] = {fid: 0 for fid in staged_facilities_map}
        observed_facility_in_treatment: dict[str, int] = {fid: 0 for fid in staged_facilities_map}
        observed_asset_in_transit: dict[str, int] = {aid: 0 for aid in staged_assets_map}

        for rec_key in sorted(raw_casualties):
            _require_nonempty_str(rec_key, "medical.casualties key")
            record = self._parse_runtime_casualty(
                raw_casualties[rec_key],
                expected_record_key=rec_key,
                sim_time=sim_time,
                facilities=staged_facilities_map,
                assets=staged_assets_map,
                routes=staged_routes_map,
                is_archived=False,
            )
            if record.outcome is None:
                if record.status in _ADMITTED_BED_STATUSES:
                    if record.facility_id is None:
                        raise ValueError(
                            f"Active admitted casualty {rec_key!r} ({record.status}) is missing facility_id",
                        )
                    observed_facility_patients[record.facility_id] += 1
                    if record.status == "IN_TREATMENT":
                        observed_facility_in_treatment[record.facility_id] += 1
                if record.status == "EVACUATING":
                    if record.evacuation_asset_id is None:
                        raise ValueError(
                            f"Evacuating casualty {rec_key!r} is missing evacuation_asset_id",
                        )
                    observed_asset_in_transit[record.evacuation_asset_id] += 1

            # Split-brain cross-validation against live/staged Unit.personnel!
            if expected_units is not None:
                self._validate_casualty_against_live_unit(record, expected_units)

            staged_casualties.append((rec_key, record))

        staged_archived: list[CasualtyRecord] = []
        for idx, raw_entry in enumerate(raw_archived):
            archived_rec = self._parse_runtime_casualty(
                raw_entry,
                expected_record_key=None,
                sim_time=sim_time,
                facilities=staged_facilities_map,
                assets=staged_assets_map,
                routes=staged_routes_map,
                is_archived=True,
            )
            if archived_rec.outcome != "RTD":
                raise ValueError(
                    f"archived_casualties[{idx}] must have outcome='RTD'; got {archived_rec.outcome!r}",
                )
            archived_key = casualty_key(archived_rec.unit_id, archived_rec.member_id)
            if archived_key not in raw_casualties:
                raise ValueError(
                    f"archived_casualties[{idx}] member {archived_key!r} lacks a subsequent active record",
                )
            staged_archived.append(archived_rec)

        # Verify exact occupancy, staff concurrency, and evacuation-slot conservation!
        for fid, fac in sorted(staged_facilities_map.items()):
            if fac.current_patients != observed_facility_patients[fid]:
                raise ValueError(
                    f"Medical facility {fid!r} current_patients ({fac.current_patients}) "
                    f"disagrees with active admitted casualty count ({observed_facility_patients[fid]})",
                )
            staff_limit = int(fac.staff_count if fac.staff_count is not None else fac.capacity)
            if observed_facility_in_treatment[fid] > staff_limit:
                raise ValueError(
                    f"Medical facility {fid!r} active IN_TREATMENT count "
                    f"({observed_facility_in_treatment[fid]}) exceeds staff_count ({staff_limit})",
                )
        for aid, asset in sorted(staged_assets_map.items()):
            if asset.in_transit_patients != observed_asset_in_transit[aid]:
                raise ValueError(
                    f"Evacuation asset {aid!r} in_transit_patients ({asset.in_transit_patients}) "
                    f"disagrees with EVACUATING casualty count ({observed_asset_in_transit[aid]})",
                )

        plan_payload = {
            "schema_version": _MEDICAL_CHECKPOINT_SCHEMA_VERSION,
            "runtime_owned": True,
            "configuration_fingerprint": self._configuration_fingerprint,
            "sim_time": sim_time,
            "facilities": {fid: _serialize_facility(staged_facilities_map[fid]) for fid in sorted(staged_facilities_map)},
            "evacuation_assets": {aid: _serialize_asset(staged_assets_map[aid]) for aid in sorted(staged_assets_map)},
            "evacuation_routes": {rid: _serialize_route(staged_routes_map[rid]) for rid in sorted(staged_routes_map)},
            "casualties": {mid: _serialize_casualty(c, include_extended=True) for mid, c in staged_casualties},
            "archived_casualties": [_serialize_casualty(c, include_extended=True) for c in staged_archived],
        }
        return MedicalEngineStatePlan(
            owner_id=id(self),
            fingerprint=_canonical_sha256(plan_payload),
            sim_time=sim_time,
            facilities=tuple((fid, staged_facilities_map[fid]) for fid in sorted(staged_facilities_map)),
            evacuation_assets=tuple((aid, staged_assets_map[aid]) for aid in sorted(staged_assets_map)),
            evacuation_routes=tuple((rid, staged_routes_map[rid]) for rid in sorted(staged_routes_map)),
            casualties=tuple(staged_casualties),
            archived_casualties=tuple(staged_archived),
        )

    def _parse_runtime_casualty(
        self,
        raw: Any,
        *,
        expected_record_key: str | None,
        sim_time: float,
        facilities: Mapping[str, MedicalFacility],
        assets: Mapping[str, EvacuationAsset],
        routes: Mapping[str, EvacuationRoute],
        is_archived: bool,
    ) -> CasualtyRecord:
        expected_keys = {
            "unit_id",
            "member_id",
            "severity",
            "facility_id",
            "triage_priority",
            "treatment_start",
            "estimated_completion",
            "outcome",
            "status",
            "side",
            "unit_type",
            "origin_position",
            "injury_time",
            "admission_time",
            "triage_ready_time",
            "evacuation_route_id",
            "evacuation_asset_id",
            "evacuation_origin_facility_id",
            "evacuation_target_facility_id",
            "evacuation_arrival_time",
            "has_organic_medic",
            "stabilized_at_role1",
            "class_viii_consumed",
            "supply_shortage_reported",
            "overflow_reported",
            "evacuation_failed_reported",
            "episode",
        }
        if not isinstance(raw, Mapping) or set(raw) != expected_keys:
            raise ValueError("Checkpoint medical casualty record has invalid key topology")
        mid = _require_nonempty_str(raw["member_id"], "casualty.member_id")
        uid = _require_nonempty_str(raw["unit_id"], f"casualty {mid} unit_id")
        if expected_record_key is not None and expected_record_key != casualty_key(uid, mid):
            raise ValueError(
                f"Checkpoint casualty key {expected_record_key!r} != {casualty_key(uid, mid)!r}",
            )
        side = _require_nonempty_str(raw["side"], f"casualty {mid} side")
        unit_type = raw["unit_type"]
        if type(unit_type) is not str:
            raise ValueError(f"casualty {mid} unit_type must be a string")
        severity = _require_strict_int(raw["severity"], f"casualty {mid} severity", min_value=1, max_value=3)
        tp_int = _require_strict_int(raw["triage_priority"], f"casualty {mid} triage_priority")
        try:
            triage_priority = TriagePriority(tp_int)
        except ValueError as exc:
            raise ValueError(f"casualty {mid} invalid triage_priority {tp_int}") from exc
        status = raw["status"]
        if status not in _VALID_CASUALTY_STATUSES:
            raise ValueError(f"casualty {mid} invalid status {status!r}")
        outcome = raw["outcome"]
        if outcome is not None and outcome not in _VALID_OUTCOMES:
            raise ValueError(f"casualty {mid} invalid outcome {outcome!r}")
        if (outcome is None) == (status in ("TREATED", "DIED_OF_WOUNDS")):
            raise ValueError(
                f"casualty {mid} terminal status {status!r} disagrees with outcome {outcome!r}",
            )
        if status == "DIED_OF_WOUNDS" and outcome != "DIED_OF_WOUNDS":
            raise ValueError(f"casualty {mid} status DIED_OF_WOUNDS requires outcome DIED_OF_WOUNDS")

        fac_id = raw["facility_id"]
        if fac_id is not None:
            _require_nonempty_str(fac_id, f"casualty {mid} facility_id")
            if fac_id not in facilities:
                raise ValueError(f"casualty {mid} references unknown facility {fac_id!r}")
            if facilities[fac_id].side != side:
                raise ValueError(f"casualty {mid} facility {fac_id!r} crosses sides")

        origin_pos = (
            None
            if raw["origin_position"] is None
            else _require_position(raw["origin_position"], f"casualty {mid} origin_position")
        )
        injury_time = _require_finite_float(
            raw["injury_time"],
            f"casualty {mid} injury_time",
            min_value=0.0,
            max_value=sim_time + 1e-9,
        )
        admission_time = (
            None
            if raw["admission_time"] is None
            else _require_finite_float(
                raw["admission_time"],
                f"casualty {mid} admission_time",
                min_value=injury_time - 1e-9,
                max_value=sim_time + 1e-9,
            )
        )
        triage_ready_time = (
            None
            if raw["triage_ready_time"] is None
            else _require_finite_float(
                raw["triage_ready_time"],
                f"casualty {mid} triage_ready_time",
                min_value=injury_time - 1e-9,
            )
        )
        treatment_start = (
            None
            if raw["treatment_start"] is None
            else _require_finite_float(
                raw["treatment_start"],
                f"casualty {mid} treatment_start",
                min_value=injury_time - 1e-9,
                max_value=sim_time + 1e-9,
            )
        )
        estimated_completion = (
            None
            if raw["estimated_completion"] is None
            else _require_finite_float(
                raw["estimated_completion"],
                f"casualty {mid} estimated_completion",
                min_value=injury_time - 1e-9,
            )
        )
        if treatment_start is not None and admission_time is not None and treatment_start + 1e-9 < admission_time:
            raise ValueError(f"casualty {mid} treatment_start precedes admission_time")
        if estimated_completion is not None:
            if treatment_start is None or estimated_completion + 1e-9 < treatment_start:
                raise ValueError(f"casualty {mid} estimated_completion precedes treatment_start")
        if status == "IN_TREATMENT" and (treatment_start is None or estimated_completion is None):
            raise ValueError(f"casualty {mid} IN_TREATMENT requires treatment_start and estimated_completion")

        evac_route_id = raw["evacuation_route_id"]
        if evac_route_id is not None:
            _require_nonempty_str(evac_route_id, f"casualty {mid} evacuation_route_id")
            if evac_route_id not in routes or routes[evac_route_id].side != side:
                raise ValueError(f"casualty {mid} references invalid evacuation route {evac_route_id!r}")
        evac_asset_id = raw["evacuation_asset_id"]
        if evac_asset_id is not None:
            _require_nonempty_str(evac_asset_id, f"casualty {mid} evacuation_asset_id")
            if evac_asset_id not in assets or assets[evac_asset_id].side != side:
                raise ValueError(f"casualty {mid} references invalid evacuation asset {evac_asset_id!r}")
        evac_origin_fid = raw["evacuation_origin_facility_id"]
        if evac_origin_fid is not None:
            _require_nonempty_str(evac_origin_fid, f"casualty {mid} evacuation_origin_facility_id")
            if evac_origin_fid not in facilities or facilities[evac_origin_fid].side != side:
                raise ValueError(f"casualty {mid} references invalid origin facility {evac_origin_fid!r}")
        evac_target_fid = raw["evacuation_target_facility_id"]
        if evac_target_fid is not None:
            _require_nonempty_str(evac_target_fid, f"casualty {mid} evacuation_target_facility_id")
            if evac_target_fid not in facilities or facilities[evac_target_fid].side != side:
                raise ValueError(f"casualty {mid} references invalid target facility {evac_target_fid!r}")
        evac_arrival = (
            None
            if raw["evacuation_arrival_time"] is None
            else _require_finite_float(
                raw["evacuation_arrival_time"],
                f"casualty {mid} evacuation_arrival_time",
                min_value=injury_time - 1e-9,
            )
        )
        if status == "EVACUATING" and (
            evac_asset_id is None or evac_target_fid is None or evac_arrival is None
        ):
            raise ValueError(f"casualty {mid} EVACUATING requires asset, target facility, and arrival time")

        for bool_field in (
            "has_organic_medic",
            "stabilized_at_role1",
            "supply_shortage_reported",
            "overflow_reported",
            "evacuation_failed_reported",
        ):
            if type(raw[bool_field]) is not bool:
                raise ValueError(f"casualty {mid} {bool_field} must be boolean")

        raw_consumed = raw["class_viii_consumed"]
        if not isinstance(raw_consumed, Mapping):
            raise ValueError(f"casualty {mid} class_viii_consumed must be a mapping")
        consumed: dict[str, float] = {}
        for item_id in sorted(raw_consumed):
            _require_nonempty_str(item_id, f"casualty {mid} consumed item_id")
            qty = _require_finite_float(
                raw_consumed[item_id],
                f"casualty {mid} class_viii_consumed[{item_id!r}]",
                min_value=1e-12,
            )
            if self._supply_item_loader is not None:
                try:
                    defn = self._supply_item_loader.get_definition(item_id)
                except KeyError as exc:
                    raise ValueError(
                        f"casualty {mid} references unknown Class VIII item {item_id!r}",
                    ) from exc
                if defn.supply_class_enum != SupplyClass.CLASS_VIII:
                    raise ValueError(
                        f"casualty {mid} item {item_id!r} is {defn.supply_class}, not CLASS_VIII",
                    )
            consumed[item_id] = qty
        if not is_archived and status == "IN_TREATMENT" and not consumed:
            raise ValueError(
                f"casualty {mid} IN_TREATMENT must record consumed Class VIII supplies",
            )

        episode = _require_strict_int(raw["episode"], f"casualty {mid} episode", min_value=1)
        return CasualtyRecord(
            unit_id=uid,
            member_id=mid,
            severity=severity,
            facility_id=fac_id,
            triage_priority=triage_priority,
            treatment_start=treatment_start,
            estimated_completion=estimated_completion,
            outcome=outcome,
            status=status,
            side=side,
            unit_type=unit_type,
            origin_position=origin_pos,
            injury_time=injury_time,
            admission_time=admission_time,
            triage_ready_time=triage_ready_time,
            evacuation_route_id=evac_route_id,
            evacuation_asset_id=evac_asset_id,
            evacuation_origin_facility_id=evac_origin_fid,
            evacuation_target_facility_id=evac_target_fid,
            evacuation_arrival_time=evac_arrival,
            has_organic_medic=raw["has_organic_medic"],
            stabilized_at_role1=raw["stabilized_at_role1"],
            class_viii_consumed=consumed,
            supply_shortage_reported=raw["supply_shortage_reported"],
            overflow_reported=raw["overflow_reported"],
            evacuation_failed_reported=raw["evacuation_failed_reported"],
            episode=episode,
        )

    @staticmethod
    def _validate_casualty_against_live_unit(
        record: CasualtyRecord,
        expected_units: Mapping[str, Any],
    ) -> None:
        """Fail closed if medical patient state diverges from live Unit.personnel."""
        unit = expected_units.get(record.unit_id)
        if unit is None:
            raise ValueError(
                f"Medical casualty {record.member_id!r} references missing unit {record.unit_id!r}",
            )
        unit_side = unit.side if isinstance(unit.side, str) else unit.side.value
        if unit_side != record.side:
            raise ValueError(
                f"Medical casualty {record.member_id!r} side {record.side!r} "
                f"disagrees with unit {record.unit_id!r} side {unit_side!r}",
            )
        matching = [
            member
            for member in getattr(unit, "personnel", ())
            if member.member_id == record.member_id
        ]
        if len(matching) != 1:
            raise ValueError(
                f"Medical casualty {record.member_id!r} does not exist uniquely on unit {record.unit_id!r}",
            )
        member = matching[0]
        live_injury = member.injury
        if record.outcome is None:
            if int(live_injury) != record.severity:
                raise ValueError(
                    f"Split-brain medical state for active patient {record.member_id!r}: "
                    f"medical severity={record.severity}, Unit.personnel injury={live_injury.name}",
                )
        elif record.outcome == "DIED_OF_WOUNDS":
            if live_injury != InjuryState.KIA:
                raise ValueError(
                    f"Split-brain medical state for DOW casualty {record.member_id!r}: "
                    f"Unit.personnel injury is {live_injury.name}, expected KIA",
                )
        elif record.outcome == "RTD":
            from stochastic_warfare.entities.base import UnitStatus

            if (
                getattr(unit, "status", None) != UnitStatus.DESTROYED
                and live_injury not in (InjuryState.HEALTHY, InjuryState.MINOR_WOUND, InjuryState.KIA)
            ):
                raise ValueError(
                    f"Split-brain medical state for RTD casualty {record.member_id!r}: "
                    f"Unit.personnel injury is {live_injury.name}, expected effective crew state",
                )
        elif record.outcome == "PERMANENT_LOSS":
            if live_injury == InjuryState.HEALTHY:
                raise ValueError(
                    f"Split-brain medical state for PERMANENT_LOSS casualty {record.member_id!r}: "
                    "Unit.personnel injury cannot be HEALTHY",
                )

    def commit_state(self, plan: MedicalEngineStatePlan) -> None:
        """Commit a prevalidated restore plan atomically."""
        if not isinstance(plan, MedicalEngineStatePlan):
            raise TypeError("plan must be a MedicalEngineStatePlan")
        if plan.owner_id != id(self):
            raise ValueError("MedicalEngineStatePlan belongs to another engine instance")
        if self._runtime_owned:
            expected_payload: dict[str, Any] = {
                "schema_version": _MEDICAL_CHECKPOINT_SCHEMA_VERSION,
                "runtime_owned": True,
                "configuration_fingerprint": self._configuration_fingerprint,
                "sim_time": plan.sim_time,
                "facilities": {fid: _serialize_facility(fac) for fid, fac in plan.facilities},
                "evacuation_assets": {aid: _serialize_asset(asset) for aid, asset in plan.evacuation_assets},
                "evacuation_routes": {rid: _serialize_route(route) for rid, route in plan.evacuation_routes},
                "casualties": {mid: _serialize_casualty(rec, include_extended=True) for mid, rec in plan.casualties},
                "archived_casualties": [_serialize_casualty(rec, include_extended=True) for rec in plan.archived_casualties],
            }
        else:
            expected_payload = {
                "runtime_owned": False,
                "sim_time": plan.sim_time,
                "facilities": {fid: _serialize_facility(fac) for fid, fac in plan.facilities},
                "casualties": {mid: _serialize_casualty(rec, include_extended=False) for mid, rec in plan.casualties},
            }
        if plan.fingerprint != _canonical_sha256(expected_payload):
            raise ValueError("MedicalEngineStatePlan was mutated after staging")

        self._sim_time = plan.sim_time
        self._facilities = {
            fid: copy.deepcopy(facility)
            for fid, facility in plan.facilities
        }
        self._evacuation_assets = {
            aid: copy.deepcopy(asset)
            for aid, asset in plan.evacuation_assets
        }
        self._evacuation_routes = {
            rid: copy.deepcopy(route)
            for rid, route in plan.evacuation_routes
        }
        self._casualties = {
            mid: copy.deepcopy(record)
            for mid, record in plan.casualties
        }
        self._archived_casualties = [
            copy.deepcopy(record)
            for record in plan.archived_casualties
        ]

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Any] | None = None,
        expected_elapsed_s: float | None = None,
        expected_depot_sides: Mapping[str, str] | None = None,
    ) -> None:
        """Validate and atomically restore from checkpoint."""
        plan = self.stage_state(
            state,
            expected_units=expected_units,
            expected_elapsed_s=expected_elapsed_s,
            expected_depot_sides=expected_depot_sides,
        )
        self.commit_state(plan)
