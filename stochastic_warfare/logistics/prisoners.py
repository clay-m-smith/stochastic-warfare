"""Prisoner of war handling — authoritative surrender intake and POW lifecycle.

Implements the Phase 120 / REM-033 runtime-owned POW lifecycle:

- **One typed atomic surrender transaction** (:meth:`PrisonerEngine.execute_surrender`)
  coordinating :class:`~stochastic_warfare.morale.runtime.MoraleRuntime`
  (``ROUTED -> SURRENDERED``, ``UnitStatus.SURRENDERED``, route removal) with
  real captor provenance, exact personnel disposition, deterministic evasion
  on ``ModuleId.LOGISTICS``, and post-commit ordered event publication.
- **Guard burden & combat readiness** (FM 3-63, FM 3-19.40, ATP 3-39.10):
  default 1:10 guard-to-prisoner ratio deducted from holding unit combat
  strength with deterministic guard-duty fatigue accrual.
- **Class I sustainment** (Geneva Convention III Art. 26, ATP 4-90 App. C,
  ATP 4-44 App. A): catalog-backed ``ration_mre`` (0.125/hr = 3 MRE/day) and
  ``water_potable`` (0.2375 L/hr = 5.7 L/day temperate, 2x >= 35 C) debited
  from the holding unit's :class:`~stochastic_warfare.logistics.stockpile.StockpileManager`
  inventory.
- **Continuous-time escape hazard** (GC III Art. 91, FM 3-63 Ch. 2–4):
  tick-rate-invariant ``Binomial(N, 1 - exp(-lambda * dt_h))`` on
  ``ModuleId.LOGISTICS`` driven by processing phase, guard deficit, and Class I
  shortfalls.
- **Processing, custody transfer, reachable-depot evacuation, and release**
  (FM 3-63 Ch. 2–3, GC III Art. 19 & 118).
- **v119 ``TYPED_ATOMIC`` checkpointing** (``get_state`` / ``stage_state`` /
  ``commit_state`` / ``set_state``) cross-validated atomically against
  :class:`~stochastic_warfare.morale.runtime.MoraleRuntime` and the live roster.
"""

from __future__ import annotations

import copy
import enum
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, field_validator

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import CrewRole, InjuryState, PersonnelManager
from stochastic_warfare.logistics.events import (
    PrisonerCapturedEvent,
    PrisonerEscapedEvent,
    PrisonerReleasedEvent,
    PrisonerSupplyShortfallEvent,
    PrisonerTransferredEvent,
)
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.morale.events import MoraleStateChangeEvent, SurrenderEvent
from stochastic_warfare.morale.runtime import (
    MoraleRuntime,
    MoraleStateRecord,
    MoraleSurrenderPlan,
)
from stochastic_warfare.morale.state import MoraleState, MoraleTransitionCause

logger = get_logger(__name__)

_PRISONER_CHECKPOINT_SCHEMA_VERSION = 2
_MRE_WEIGHT_KG = 0.85  # data/logistics/supply_items/class_i.yaml ration_mre
_CLASS_I = int(SupplyClass.CLASS_I)

_TOP_LEVEL_STATE_KEYS = frozenset({
    "schema_version",
    "runtime_owned",
    "next_id",
    "sim_time_hours",
    "surrender_records",
    "groups",
})
_SURRENDER_RECORD_KEYS = frozenset({
    "surrendering_unit_id",
    "surrendering_side",
    "capturing_unit_id",
    "capturing_side",
    "surrender_time_s",
    "living_personnel_count",
    "personnel_surrendered",
    "personnel_escaped",
    "captured_member_ids",
    "escaped_member_ids",
    "prisoner_group_id",
})
_GROUP_STATE_KEYS = frozenset({
    "group_id",
    "surrendering_unit_id",
    "capturing_unit_id",
    "capturing_side",
    "current_holder_unit_id",
    "side_captured",
    "position",
    "initial_count",
    "count",
    "escaped_at_capture",
    "escaped_in_custody",
    "released_count",
    "held_member_ids",
    "escaped_member_ids",
    "released_member_ids",
    "status",
    "captured_time_s",
    "processing_elapsed",
    "holding_elapsed_hours",
    "evacuation_destination_id",
    "release_reason",
    "treatment_level",
    "interrogation_stress",
    "intelligence_yielded",
    "cumulative_ration_demand",
    "cumulative_water_demand",
    "cumulative_ration_consumed",
    "cumulative_water_consumed",
    "cumulative_ration_shortfall",
    "cumulative_water_shortfall",
})


# ---------------------------------------------------------------------------
# Strict validation helpers
# ---------------------------------------------------------------------------


def _require_strict_bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be a strict boolean")
    return value


def _require_strict_int(
    value: Any,
    label: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a strict integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must be <= {maximum}")
    return value


def _require_finite_float(
    value: Any,
    label: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{label} must be finite")
    if strictly_positive and parsed <= 0.0:
        raise ValueError(f"{label} must be positive")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{label} must be >= {minimum:g}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{label} must be <= {maximum:g}")
    return parsed


def _require_nonempty_trimmed_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty trimmed string")
    return value


def _require_trimmed_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"{label} must be a trimmed string")
    return value


def _require_member_id_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list of member IDs")
    parsed: list[str] = []
    seen: set[str] = set()
    for idx, raw in enumerate(value):
        mid = _require_nonempty_trimmed_str(raw, f"{label}[{idx}]")
        if mid in seen:
            raise ValueError(f"{label} contains duplicate member ID {mid!r}")
        seen.add(mid)
        parsed.append(mid)
    return tuple(parsed)


def _unit_side_str(unit: Unit) -> str:
    side = unit.side
    return str(side.value) if hasattr(side, "value") else str(side)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class TreatmentLevel(enum.IntEnum):
    """Prisoner treatment levels."""

    STANDARD = 0
    MISTREATED = 1
    TORTURED = 2


class PrisonerStatus(enum.StrEnum):
    """Lifecycle status of a prisoner group."""

    UNPROCESSED = "UNPROCESSED"
    PROCESSING = "PROCESSING"
    HELD = "HELD"
    EVACUATED = "EVACUATED"
    RELEASED = "RELEASED"
    ESCAPED = "ESCAPED"


_ACTIVE_CUSTODY_STATUSES = frozenset({
    PrisonerStatus.UNPROCESSED,
    PrisonerStatus.PROCESSING,
    PrisonerStatus.HELD,
})


# ---------------------------------------------------------------------------
# Captor eligibility & provenance selection
# ---------------------------------------------------------------------------


def _is_airborne(unit: Unit) -> bool:
    if unit.domain is not Domain.AERIAL:
        return False
    flight_state = getattr(unit, "flight_state", None)
    if flight_state is not None:
        return int(flight_state) != 0  # FlightState.GROUNDED == 0
    air_posture = getattr(unit, "air_posture", None)
    if air_posture is not None:
        return int(air_posture) != 0  # AirPosture.GROUNDED == 0
    return True


def _is_submerged(unit: Unit) -> bool:
    if unit.domain is Domain.SUBMARINE or getattr(unit, "is_submarine", False):
        depth = getattr(unit, "depth", 0.0)
        return not isinstance(depth, bool) and isinstance(depth, (int, float)) and float(depth) > 0.0
    return False


def unit_can_capture(
    captor: Unit,
    target: Unit,
    *,
    max_radius_m: float,
) -> tuple[bool, float]:
    """Return ``(eligible, distance_m)`` for physical custody capture.

    Enforces FM 3-63 Ch. 2 / Geneva Convention III Art. 4 physical custody
    preconditions:

    - *captor* must be an ``ACTIVE`` opposing-side unit with effective
      personnel (if personnel records are present).
    - Airborne aircraft and submerged submarines cannot physically capture
      or be captured.
    - Surface domains must be physically compatible:
      ``GROUND``/``AMPHIBIOUS`` can capture ``GROUND``/``AMPHIBIOUS`` and
      grounded ``AERIAL``; ``NAVAL``/``AMPHIBIOUS`` can capture surface
      ``NAVAL``/``AMPHIBIOUS`` and surfaced ``SUBMARINE``.
    - 2D ENU distance must be finite and ``<= max_radius_m``.
    """
    radius = _require_finite_float(
        max_radius_m,
        "max_radius_m",
        strictly_positive=True,
    )
    if not isinstance(captor, Unit) or not isinstance(target, Unit):
        return False, float("inf")
    if captor.entity_id == target.entity_id:
        return False, float("inf")
    captor_side = _unit_side_str(captor)
    target_side = _unit_side_str(target)
    if not captor_side or not target_side or captor_side == target_side:
        return False, float("inf")
    if captor.status is not UnitStatus.ACTIVE:
        return False, float("inf")
    if captor.personnel and PersonnelManager.effective_count(captor.personnel) <= 0:
        return False, float("inf")

    if _is_airborne(captor) or _is_airborne(target):
        return False, float("inf")
    if _is_submerged(captor) or _is_submerged(target):
        return False, float("inf")

    # Domain compatibility for physical custody
    if target.domain in (Domain.GROUND, Domain.AMPHIBIOUS):
        if captor.domain not in (Domain.GROUND, Domain.AMPHIBIOUS):
            return False, float("inf")
    elif target.domain is Domain.AERIAL:
        # Grounded aircraft only (airborne already rejected above)
        if captor.domain not in (Domain.GROUND, Domain.AMPHIBIOUS):
            return False, float("inf")
    elif target.domain in (Domain.NAVAL, Domain.SUBMARINE):
        if captor.domain not in (Domain.NAVAL, Domain.AMPHIBIOUS):
            return False, float("inf")
    else:
        return False, float("inf")

    dx = float(captor.position.easting) - float(target.position.easting)
    dy = float(captor.position.northing) - float(target.position.northing)
    distance_m = math.hypot(dx, dy)
    if not math.isfinite(distance_m) or distance_m > radius:
        return False, distance_m
    return True, distance_m


def select_capturing_unit(
    surrendering_unit: Unit,
    candidate_enemies: Sequence[Unit],
    *,
    max_radius_m: float,
) -> tuple[Unit, float] | None:
    """Deterministically select the nearest eligible capturing unit, or ``None``.

    Never fabricates a captor from an arbitrary opposing side. Ties break
    lexicographically by ``captor.entity_id``.
    """
    best: tuple[float, str, Unit] | None = None
    for candidate in candidate_enemies:
        eligible, dist = unit_can_capture(
            candidate,
            surrendering_unit,
            max_radius_m=max_radius_m,
        )
        if not eligible:
            continue
        key = (dist, candidate.entity_id)
        if best is None or key < (best[0], best[1]):
            best = (dist, candidate.entity_id, candidate)
    if best is None:
        return None
    return best[2], best[0]


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SurrenderRecord:
    """Immutable provenance record for one committed unit surrender."""

    surrendering_unit_id: str
    surrendering_side: str
    capturing_unit_id: str
    capturing_side: str
    surrender_time_s: float
    living_personnel_count: int
    personnel_surrendered: int
    personnel_escaped: int
    captured_member_ids: tuple[str, ...]
    escaped_member_ids: tuple[str, ...]
    prisoner_group_id: str

    def to_state(self) -> dict[str, Any]:
        return {
            "surrendering_unit_id": self.surrendering_unit_id,
            "surrendering_side": self.surrendering_side,
            "capturing_unit_id": self.capturing_unit_id,
            "capturing_side": self.capturing_side,
            "surrender_time_s": float(self.surrender_time_s),
            "living_personnel_count": int(self.living_personnel_count),
            "personnel_surrendered": int(self.personnel_surrendered),
            "personnel_escaped": int(self.personnel_escaped),
            "captured_member_ids": list(self.captured_member_ids),
            "escaped_member_ids": list(self.escaped_member_ids),
            "prisoner_group_id": self.prisoner_group_id,
        }


@dataclass
class PrisonerGroup:
    """A group of prisoners held together through the POW lifecycle."""

    group_id: str
    count: int
    capturing_unit_id: str
    position: Position
    side_captured: str
    status: str = PrisonerStatus.UNPROCESSED
    processing_elapsed: float = 0.0
    treatment_level: int = int(TreatmentLevel.STANDARD)
    interrogation_stress: float = 0.0
    intelligence_yielded: bool = False
    surrendering_unit_id: str = ""
    capturing_side: str = ""
    current_holder_unit_id: str = ""
    initial_count: int = -1
    escaped_at_capture: int = 0
    escaped_in_custody: int = 0
    released_count: int = 0
    held_member_ids: tuple[str, ...] = ()
    escaped_member_ids: tuple[str, ...] = ()
    released_member_ids: tuple[str, ...] = ()
    captured_time_s: float = 0.0
    holding_elapsed_hours: float = 0.0
    evacuation_destination_id: str = ""
    release_reason: str = ""
    cumulative_ration_demand: float = 0.0
    cumulative_water_demand: float = 0.0
    cumulative_ration_consumed: float = 0.0
    cumulative_water_consumed: float = 0.0
    cumulative_ration_shortfall: float = 0.0
    cumulative_water_shortfall: float = 0.0

    def __post_init__(self) -> None:
        if not self.current_holder_unit_id:
            self.current_holder_unit_id = self.capturing_unit_id
        if self.initial_count < 0:
            self.initial_count = (
                int(self.count) + int(self.escaped_in_custody) + int(self.released_count)
            )
        self.status = PrisonerStatus(str(self.status))
        self.treatment_level = int(TreatmentLevel(int(self.treatment_level)))

    @property
    def in_tactical_custody(self) -> bool:
        """Return True while the group requires tactical guards and unit rations."""
        return self.status in _ACTIVE_CUSTODY_STATUSES and self.count > 0

    def to_state(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "surrendering_unit_id": self.surrendering_unit_id,
            "capturing_unit_id": self.capturing_unit_id,
            "capturing_side": self.capturing_side,
            "current_holder_unit_id": self.current_holder_unit_id,
            "side_captured": self.side_captured,
            "position": [
                float(self.position.easting),
                float(self.position.northing),
                float(self.position.altitude),
            ],
            "initial_count": int(self.initial_count),
            "count": int(self.count),
            "escaped_at_capture": int(self.escaped_at_capture),
            "escaped_in_custody": int(self.escaped_in_custody),
            "released_count": int(self.released_count),
            "held_member_ids": list(self.held_member_ids),
            "escaped_member_ids": list(self.escaped_member_ids),
            "released_member_ids": list(self.released_member_ids),
            "status": str(self.status),
            "captured_time_s": float(self.captured_time_s),
            "processing_elapsed": float(self.processing_elapsed),
            "holding_elapsed_hours": float(self.holding_elapsed_hours),
            "evacuation_destination_id": self.evacuation_destination_id,
            "release_reason": self.release_reason,
            "treatment_level": int(self.treatment_level),
            "interrogation_stress": float(self.interrogation_stress),
            "intelligence_yielded": bool(self.intelligence_yielded),
            "cumulative_ration_demand": float(self.cumulative_ration_demand),
            "cumulative_water_demand": float(self.cumulative_water_demand),
            "cumulative_ration_consumed": float(self.cumulative_ration_consumed),
            "cumulative_water_consumed": float(self.cumulative_water_consumed),
            "cumulative_ration_shortfall": float(self.cumulative_ration_shortfall),
            "cumulative_water_shortfall": float(self.cumulative_water_shortfall),
        }


# ---------------------------------------------------------------------------
# Configuration (Tier 1 sourced, strict Pydantic)
# ---------------------------------------------------------------------------


class PrisonerConfig(BaseModel):
    """Doctrinally sourced parameters for POW handling.

    Sources:
    - FM 3-63 (*Detainee Operations*) & FM 3-19.40 / ATP 3-39.10:
      1:10 baseline tactical guard ratio, 2.0 h POC/DCP processing, 12.0 h
      tactical DCP evacuation target.
    - Geneva Convention III (1949), Art. 4, 19, 26, 91, 118:
      physical custody, timely evacuation, troop-parity rations/water,
      escape semantics, release/repatriation.
    - ATP 4-90 App. C & ATP 4-44 App. A (aligned to
      ``data/logistics/supply_items/class_i.yaml`` and ``ConsumptionConfig``):
      0.125 ``ration_mre``/hr (3 MRE/day) and 0.2375 ``water_potable`` L/hr
      (5.7 L/day temperate, 2x at >= 35 C).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    processing_time_hours: float = 2.0
    evacuation_delay_hours: float = 12.0
    auto_evacuate: bool = True
    guard_ratio: int = 10
    capture_radius_m: float = 2000.0
    ration_mre_per_prisoner_per_hour: float = 0.125
    water_liters_per_prisoner_per_hour: float = 0.2375
    hot_weather_water_multiplier: float = 2.0
    hot_weather_threshold_c: float = 35.0
    initial_escape_base_prob: float = 0.15
    base_escape_rate_per_hour: float = 0.002
    processing_escape_multiplier: float = 1.5
    guard_deficit_escape_multiplier: float = 9.0
    shortfall_escape_multiplier: float = 1.0
    guard_fatigue_per_hour: float = 0.02
    interrogation_base_delay_hours: float = 8.0
    stress_yield_multiplier: float = 2.0
    stress_reliability_penalty: float = 0.4

    @field_validator("auto_evacuate", mode="before")
    @classmethod
    def _validate_bool(cls, value: Any, info: Any) -> bool:
        return _require_strict_bool(value, info.field_name)

    @field_validator("guard_ratio", mode="before")
    @classmethod
    def _validate_guard_ratio(cls, value: Any) -> int:
        return _require_strict_int(value, "guard_ratio", minimum=1)

    @field_validator(
        "evacuation_delay_hours",
        "capture_radius_m",
        "interrogation_base_delay_hours",
        mode="before",
    )
    @classmethod
    def _validate_positive_float(cls, value: Any, info: Any) -> float:
        return _require_finite_float(
            value,
            info.field_name,
            strictly_positive=True,
        )

    @field_validator(
        "processing_time_hours",
        "ration_mre_per_prisoner_per_hour",
        "water_liters_per_prisoner_per_hour",
        "base_escape_rate_per_hour",
        "guard_deficit_escape_multiplier",
        "shortfall_escape_multiplier",
        "guard_fatigue_per_hour",
        "stress_yield_multiplier",
        mode="before",
    )
    @classmethod
    def _validate_nonnegative_float(cls, value: Any, info: Any) -> float:
        return _require_finite_float(value, info.field_name, minimum=0.0)

    @field_validator(
        "hot_weather_water_multiplier",
        "processing_escape_multiplier",
        mode="before",
    )
    @classmethod
    def _validate_ge_one(cls, value: Any, info: Any) -> float:
        return _require_finite_float(value, info.field_name, minimum=1.0)

    @field_validator("hot_weather_threshold_c", mode="before")
    @classmethod
    def _validate_finite_temp(cls, value: Any) -> float:
        return _require_finite_float(value, "hot_weather_threshold_c")

    @field_validator(
        "initial_escape_base_prob",
        "stress_reliability_penalty",
        mode="before",
    )
    @classmethod
    def _validate_unit_interval(cls, value: Any, info: Any) -> float:
        return _require_finite_float(
            value,
            info.field_name,
            minimum=0.0,
            maximum=1.0,
        )


# ---------------------------------------------------------------------------
# Interrogation, transaction, and checkpoint plan records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InterrogationResult:
    """Result of a prisoner interrogation."""

    intelligence_type: str
    reliability: float
    delay_hours: float
    value: float


@dataclass(frozen=True, slots=True)
class _SurrenderIntakePlan:
    """Owner-bound reversible prisoner-side plan for one surrender."""

    owner_token: object
    previous_next_id: int
    new_next_id: int
    surrender_record: SurrenderRecord
    group: PrisonerGroup | None
    timestamp: datetime


@dataclass(frozen=True, slots=True)
class SurrenderTransactionResult:
    """Immutable receipt returned by one committed surrender transaction."""

    surrendering_unit_id: str
    surrendering_side: str
    capturing_unit_id: str
    capturing_side: str
    surrender_time_s: float
    living_personnel_count: int
    personnel_surrendered: int
    personnel_escaped: int
    captured_member_ids: tuple[str, ...]
    escaped_member_ids: tuple[str, ...]
    prisoner_group_id: str
    morale_event: MoraleStateChangeEvent
    surrender_event: SurrenderEvent
    captured_event: PrisonerCapturedEvent | None


@dataclass(frozen=True, slots=True)
class PrisonerRestorePlan:
    """Validated, owner-bound v119 ``TYPED_ATOMIC`` restore plan."""

    owner_token: object
    runtime_owned: bool
    next_id: int
    sim_time_hours: float
    surrender_records: tuple[tuple[str, SurrenderRecord], ...]
    groups: tuple[tuple[str, dict[str, Any]], ...]


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class PrisonerEngine:
    """Manage surrender intake and POW groups through the full lifecycle.

    Parameters
    ----------
    event_bus : EventBus
        Publishes surrender and POW lifecycle events.
    rng : numpy.random.Generator
        Injected ``ModuleId.LOGISTICS`` deterministic PRNG stream.
    config : PrisonerConfig | None
        Doctrinally sourced POW configuration.
    runtime_owned : bool
        When ``True`` (production ``ScenarioLoader`` runtimes), forbids
        standalone :meth:`capture` bypasses and enforces full cross-owner
        checkpoint integrity.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: PrisonerConfig | None = None,
        *,
        runtime_owned: bool = False,
    ) -> None:
        if not isinstance(rng, np.random.Generator):
            raise TypeError("PrisonerEngine requires a numpy Generator")
        if not isinstance(runtime_owned, bool):
            raise TypeError("runtime_owned must be a boolean")
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or PrisonerConfig()
        self._runtime_owned = runtime_owned
        self._groups: dict[str, PrisonerGroup] = {}
        self._surrender_records: dict[str, SurrenderRecord] = {}
        self._next_id: int = 0
        self._sim_time_hours: float = 0.0
        self._owner_token = object()

    # -- Properties --

    @property
    def rng(self) -> np.random.Generator:
        """Return the injected authoritative LOGISTICS generator."""
        return self._rng

    @property
    def config(self) -> PrisonerConfig:
        """Return the immutable POW configuration."""
        return self._config

    @property
    def runtime_owned(self) -> bool:
        """Return whether this engine is bound to a production runtime."""
        return self._runtime_owned

    @property
    def surrender_records(self) -> Mapping[str, SurrenderRecord]:
        """Return a read-only view of committed surrender provenance records."""
        return MappingProxyType(self._surrender_records)

    @property
    def groups(self) -> Mapping[str, PrisonerGroup]:
        """Return a read-only view of tracked prisoner groups."""
        return MappingProxyType(self._groups)

    # -- One Typed Atomic Surrender Transaction --

    def execute_surrender(
        self,
        *,
        morale_runtime: MoraleRuntime,
        surrendering_unit: Unit,
        capturing_unit: Unit | None,
        timestamp: datetime,
        current_time_s: float,
        cause: MoraleTransitionCause = MoraleTransitionCause.SURRENDER,
        morale_rng_rollback_state: dict[str, Any] | None = None,
    ) -> SurrenderTransactionResult:
        """Execute one atomic surrender-to-POW transaction across morale and logistics.

        Prevalidates all preconditions before mutating state or drawing RNG:
        - Rejects absent, inactive, same-side, out-of-range, or domain-incompatible
          captors (never fabricates a captor).
        - Rejects inactive (``DISABLED``/``DESTROYED``), non-``ROUTED``/``ROUTING``,
          or already-surrendered/duplicate units.
        - Atomically commits ``MoraleRuntime`` (``ROUTED -> SURRENDERED``,
          ``UnitStatus.SURRENDERED``, ``speed=0.0``, active route removal) together
          with ``PrisonerEngine`` provenance and POW group intake.
        - On any pre-publication failure, rolls back both owners and rewinds both
          ``MORALE`` and ``LOGISTICS`` RNG bit-generator states with zero events
          published.
        - Publishes ordered events (``MoraleStateChangeEvent``, ``SurrenderEvent``,
          and ``PrisonerCapturedEvent`` when ``personnel_surrendered > 0``) ONLY
          after both state commits succeed.
        """
        if not isinstance(morale_runtime, MoraleRuntime):
            raise TypeError("morale_runtime must be a MoraleRuntime")
        logistics_rng_before = copy.deepcopy(self._rng.bit_generator.state)
        morale_rng_before = (
            copy.deepcopy(morale_rng_rollback_state)
            if morale_rng_rollback_state is not None
            else copy.deepcopy(morale_runtime.rng.bit_generator.state)
        )

        morale_committed = False
        intake_committed = False
        morale_plan: MoraleSurrenderPlan | None = None
        intake_plan: _SurrenderIntakePlan | None = None
        try:
            if not isinstance(surrendering_unit, Unit):
                raise TypeError("surrendering_unit must be a Unit")
            if capturing_unit is None:
                raise ValueError(
                    f"Cannot surrender unit {surrendering_unit.entity_id!r} without a "
                    "verified capturing unit",
                )
            if not isinstance(capturing_unit, Unit):
                raise TypeError("capturing_unit must be a Unit")
            if not isinstance(timestamp, datetime):
                raise TypeError("timestamp must be a datetime")
            if timestamp == datetime.min:
                raise ValueError(
                    "Surrender transaction requires an authoritative timestamp, not datetime.min",
                )
            logical_time = _require_finite_float(
                current_time_s,
                "current_time_s",
                minimum=0.0,
            )

            unit_id = surrendering_unit.entity_id
            if unit_id in self._surrender_records:
                raise ValueError(
                    f"Duplicate surrender rejected: unit {unit_id!r} already surrendered",
                )
            if surrendering_unit.status in (UnitStatus.DISABLED, UnitStatus.DESTROYED):
                raise ValueError(
                    f"Inactive unit {unit_id!r} ({surrendering_unit.status.name}) cannot surrender",
                )
            if surrendering_unit.status is UnitStatus.SURRENDERED:
                raise ValueError(
                    f"Duplicate surrender rejected: unit {unit_id!r} status is already SURRENDERED",
                )

            eligible, distance_m = unit_can_capture(
                capturing_unit,
                surrendering_unit,
                max_radius_m=self._config.capture_radius_m,
            )
            if not eligible:
                raise ValueError(
                    f"Unit {capturing_unit.entity_id!r} is not an eligible captor for "
                    f"{unit_id!r} (status={capturing_unit.status.name}, "
                    f"distance_m={distance_m:.1f}, max_radius_m={self._config.capture_radius_m:.1f})",
                )

            capturing_side = _unit_side_str(capturing_unit)
            morale_plan = morale_runtime.prepare_surrender(
                unit_id,
                capturing_unit_id=capturing_unit.entity_id,
                capturing_side=capturing_side,
                cause=cause,
                timestamp=timestamp,
                current_time_s=logical_time,
            )
            intake_plan = self._prepare_surrender_intake(
                surrendering_unit=surrendering_unit,
                capturing_unit=capturing_unit,
                distance_m=distance_m,
                timestamp=timestamp,
                current_time_s=logical_time,
            )
            morale_event = morale_runtime.commit_surrender(morale_plan)
            morale_committed = True
            surrender_event, captured_event = self._commit_surrender_intake(
                intake_plan,
            )
            intake_committed = True
        except Exception:
            if intake_committed and intake_plan is not None:
                self._rollback_surrender_intake(intake_plan)
            if morale_committed and morale_plan is not None:
                morale_runtime.rollback_surrender(morale_plan)
            self._rng.bit_generator.state = logistics_rng_before
            morale_runtime.rng.bit_generator.state = morale_rng_before
            raise

        events_to_publish: list[Event] = [morale_event, surrender_event]
        if captured_event is not None:
            events_to_publish.append(captured_event)
        self._publish_events(
            events_to_publish,
            label="surrender transaction",
        )

        rec = intake_plan.surrender_record
        return SurrenderTransactionResult(
            surrendering_unit_id=rec.surrendering_unit_id,
            surrendering_side=rec.surrendering_side,
            capturing_unit_id=rec.capturing_unit_id,
            capturing_side=rec.capturing_side,
            surrender_time_s=rec.surrender_time_s,
            living_personnel_count=rec.living_personnel_count,
            personnel_surrendered=rec.personnel_surrendered,
            personnel_escaped=rec.personnel_escaped,
            captured_member_ids=rec.captured_member_ids,
            escaped_member_ids=rec.escaped_member_ids,
            prisoner_group_id=rec.prisoner_group_id,
            morale_event=morale_event,
            surrender_event=surrender_event,
            captured_event=captured_event,
        )

    def _prepare_surrender_intake(
        self,
        *,
        surrendering_unit: Unit,
        capturing_unit: Unit,
        distance_m: float,
        timestamp: datetime,
        current_time_s: float,
    ) -> _SurrenderIntakePlan:
        """Stage personnel disposition and deterministic capture evasion on LOGISTICS RNG."""
        unit_id = surrendering_unit.entity_id
        surrendering_side = _unit_side_str(surrendering_unit)
        capturing_side = _unit_side_str(capturing_unit)

        living_member_ids = tuple(
            sorted(
                member.member_id
                for member in surrendering_unit.personnel
                if member.injury is not InjuryState.KIA
            ),
        )
        living_count = len(living_member_ids)

        evade_count = 0
        if living_count > 0 and self._config.initial_escape_base_prob > 0.0 and distance_m > 0.0:
            p_evade = min(
                1.0,
                max(
                    0.0,
                    self._config.initial_escape_base_prob
                    * (distance_m / self._config.capture_radius_m),
                ),
            )
            if p_evade > 0.0:
                evade_count = int(self._rng.binomial(living_count, p_evade))

        captured_count = living_count - evade_count
        captured_ids = living_member_ids[:captured_count]
        escaped_ids = living_member_ids[captured_count:]

        prev_next_id = self._next_id
        if captured_count > 0:
            new_next_id = prev_next_id + 1
            group_id = f"pow_{new_next_id}"
            group: PrisonerGroup | None = PrisonerGroup(
                group_id=group_id,
                count=captured_count,
                capturing_unit_id=capturing_unit.entity_id,
                position=Position(
                    float(capturing_unit.position.easting),
                    float(capturing_unit.position.northing),
                    float(capturing_unit.position.altitude),
                ),
                side_captured=surrendering_side,
                status=PrisonerStatus.UNPROCESSED,
                surrendering_unit_id=unit_id,
                capturing_side=capturing_side,
                current_holder_unit_id=capturing_unit.entity_id,
                initial_count=captured_count,
                escaped_at_capture=evade_count,
                escaped_in_custody=0,
                released_count=0,
                held_member_ids=captured_ids,
                escaped_member_ids=(),
                released_member_ids=(),
                captured_time_s=current_time_s,
            )
        else:
            new_next_id = prev_next_id
            group_id = ""
            group = None

        record = SurrenderRecord(
            surrendering_unit_id=unit_id,
            surrendering_side=surrendering_side,
            capturing_unit_id=capturing_unit.entity_id,
            capturing_side=capturing_side,
            surrender_time_s=current_time_s,
            living_personnel_count=living_count,
            personnel_surrendered=captured_count,
            personnel_escaped=evade_count,
            captured_member_ids=captured_ids,
            escaped_member_ids=escaped_ids,
            prisoner_group_id=group_id,
        )
        return _SurrenderIntakePlan(
            owner_token=self._owner_token,
            previous_next_id=prev_next_id,
            new_next_id=new_next_id,
            surrender_record=record,
            group=group,
            timestamp=timestamp,
        )

    def _commit_surrender_intake(
        self,
        plan: _SurrenderIntakePlan,
    ) -> tuple[SurrenderEvent, PrisonerCapturedEvent | None]:
        """Commit staged provenance and prisoner group without publishing events yet."""
        if plan.owner_token is not self._owner_token:
            raise ValueError("Surrender intake plan belongs to another PrisonerEngine")
        rec = plan.surrender_record
        if rec.surrendering_unit_id in self._surrender_records:
            raise ValueError(
                f"Surrender record {rec.surrendering_unit_id!r} already committed",
            )
        if plan.group is not None and plan.group.group_id in self._groups:
            raise ValueError(
                f"Prisoner group {plan.group.group_id!r} already exists",
            )

        self._next_id = plan.new_next_id
        self._surrender_records[rec.surrendering_unit_id] = rec
        if plan.group is not None:
            self._groups[plan.group.group_id] = plan.group

        surrender_event = SurrenderEvent(
            timestamp=plan.timestamp,
            source=ModuleId.MORALE,
            unit_id=rec.surrendering_unit_id,
            capturing_side=rec.capturing_side,
            capturing_unit_id=rec.capturing_unit_id,
            personnel_surrendered=rec.personnel_surrendered,
            personnel_escaped=rec.personnel_escaped,
            prisoner_group_id=rec.prisoner_group_id,
            logical_time_s=rec.surrender_time_s,
        )
        captured_event: PrisonerCapturedEvent | None = None
        if plan.group is not None and rec.personnel_surrendered > 0:
            captured_event = PrisonerCapturedEvent(
                timestamp=plan.timestamp,
                source=ModuleId.LOGISTICS,
                capturing_unit_id=rec.capturing_unit_id,
                prisoner_count=rec.personnel_surrendered,
                side_captured=rec.surrendering_side,
                group_id=rec.prisoner_group_id,
                surrendering_unit_id=rec.surrendering_unit_id,
                capturing_side=rec.capturing_side,
                escaped_at_capture=rec.personnel_escaped,
            )
            logger.info(
                "Captured %d %s prisoners from %s by %s (%s; %d escaped at capture)",
                rec.personnel_surrendered,
                rec.surrendering_side,
                rec.surrendering_unit_id,
                rec.capturing_unit_id,
                rec.prisoner_group_id,
                rec.personnel_escaped,
            )
        return surrender_event, captured_event

    def _rollback_surrender_intake(self, plan: _SurrenderIntakePlan) -> None:
        """Undo a committed prisoner intake in place."""
        if plan.owner_token is not self._owner_token:
            raise ValueError("Surrender intake plan belongs to another PrisonerEngine")
        self._surrender_records.pop(plan.surrender_record.surrendering_unit_id, None)
        if plan.group is not None:
            self._groups.pop(plan.group.group_id, None)
        self._next_id = plan.previous_next_id

    # -- Standalone compatibility capture (rejected when runtime_owned=True) --

    def capture(
        self,
        capturing_unit_id: str,
        count: int,
        position: Position,
        side_captured: str,
        timestamp: datetime | None = None,
        *,
        capturing_side: str = "",
        surrendering_unit_id: str = "",
    ) -> PrisonerGroup:
        """Record standalone capture (rejected on production runtime-owned engines)."""
        if self._runtime_owned:
            raise RuntimeError(
                "Runtime-owned PrisonerEngine forbids direct capture(); "
                "use execute_surrender() with MoraleRuntime",
            )
        captor_id = _require_nonempty_trimmed_str(capturing_unit_id, "capturing_unit_id")
        captured_count = _require_strict_int(count, "count", minimum=1)
        captured_side = _require_nonempty_trimmed_str(side_captured, "side_captured")
        if not isinstance(position, Position):
            raise TypeError("position must be a Position")
        if timestamp is not None and not isinstance(timestamp, datetime):
            raise TypeError("timestamp must be a datetime or None")

        self._next_id += 1
        group_id = f"pow_{self._next_id}"
        group = PrisonerGroup(
            group_id=group_id,
            count=captured_count,
            capturing_unit_id=captor_id,
            position=Position(
                float(position.easting),
                float(position.northing),
                float(position.altitude),
            ),
            side_captured=captured_side,
            surrendering_unit_id=surrendering_unit_id,
            capturing_side=capturing_side,
            current_holder_unit_id=captor_id,
            initial_count=captured_count,
        )
        self._groups[group_id] = group

        if timestamp is not None:
            self._publish_events(
                (
                    PrisonerCapturedEvent(
                        timestamp=timestamp,
                        source=ModuleId.LOGISTICS,
                        capturing_unit_id=captor_id,
                        prisoner_count=captured_count,
                        side_captured=captured_side,
                        group_id=group_id,
                        surrendering_unit_id=surrendering_unit_id,
                        capturing_side=capturing_side,
                    ),
                ),
                label="prisoner capture",
            )

        logger.info("Captured %d %s prisoners (%s)", captured_count, captured_side, group_id)
        return group

    # -- Guard & readiness accounting --

    def prisoners_held_by(self, unit_id: str) -> int:
        """Return total active tactical prisoners currently guarded by *unit_id*."""
        return sum(
            group.count
            for group in self._groups.values()
            if group.in_tactical_custody and group.current_holder_unit_id == unit_id
        )

    def guards_required_for_unit(self, unit_id: str) -> int:
        """Return guards required for all active tactical prisoners held by *unit_id*."""
        held = self.prisoners_held_by(unit_id)
        if held <= 0:
            return 0
        ratio = self._config.guard_ratio
        return (held + ratio - 1) // ratio

    def assigned_guards_for_unit(self, unit: Unit) -> int:
        """Return effective personnel currently committed to guarding POWs on *unit*."""
        if unit.status is not UnitStatus.ACTIVE:
            return 0
        req = self.guards_required_for_unit(unit.entity_id)
        if req <= 0:
            return 0
        if not unit.personnel:
            return req
        effective = PersonnelManager.effective_count(unit.personnel)
        return min(effective, req)

    def available_combat_personnel(self, unit: Unit) -> int:
        """Return effective personnel remaining for combat after POW guard deduction."""
        if unit.status is not UnitStatus.ACTIVE:
            return 0
        effective = PersonnelManager.effective_count(unit.personnel)
        return max(0, effective - self.assigned_guards_for_unit(unit))

    def guard_coverage_for_unit(self, unit: Unit) -> float:
        """Return guard coverage fraction in ``[0.0, 1.0]`` for *unit*."""
        req = self.guards_required_for_unit(unit.entity_id)
        if req <= 0:
            return 1.0
        if unit.status is not UnitStatus.ACTIVE:
            return 0.0
        assigned = self.assigned_guards_for_unit(unit)
        return min(1.0, max(0.0, assigned / req))

    def guard_readiness_factor(self, unit: Unit) -> float:
        """Return fraction in ``[0.0, 1.0]`` of effective strength free from guard duty."""
        if unit.status is not UnitStatus.ACTIVE:
            return 0.0
        req = self.guards_required_for_unit(unit.entity_id)
        if req <= 0:
            return 1.0
        if not unit.personnel:
            return 1.0
        effective = PersonnelManager.effective_count(unit.personnel)
        if effective <= 0:
            return 0.0
        assigned = min(effective, req)
        return max(0.0, (effective - assigned) / effective)

    # -- Per-interval lifecycle update --

    def update(
        self,
        dt_hours: float,
        *,
        units: Sequence[Unit] | None = None,
        stockpile_manager: Any = None,
        logistics_runtime: Any = None,
        temperature_c: float = 20.0,
        timestamp: datetime | None = None,
        elapsed_s: float | None = None,
        enable_supply_network: bool = True,
    ) -> None:
        """Advance POW processing, Class I demand, guard fatigue, escapes, and evacuation.

        Consumes zero RNG draws and mutates no unit state when no active
        tactical prisoner groups exist.
        """
        dt_h = _require_finite_float(dt_hours, "dt_hours", minimum=0.0)
        temp_c = _require_finite_float(temperature_c, "temperature_c")
        if timestamp is not None and not isinstance(timestamp, datetime):
            raise TypeError("timestamp must be a datetime or None")
        if not isinstance(enable_supply_network, bool):
            raise TypeError("enable_supply_network must be boolean")

        if elapsed_s is not None:
            elapsed_val = _require_finite_float(elapsed_s, "elapsed_s", minimum=0.0)
            self._sim_time_hours = elapsed_val / 3600.0
        else:
            elapsed_val = None
            self._sim_time_hours += dt_h

        active_group_ids = [
            gid
            for gid in sorted(self._groups)
            if self._groups[gid].in_tactical_custody
        ]
        if not active_group_ids or dt_h <= 0.0:
            return

        units_by_id: dict[str, Unit] = {}
        if units is not None:
            for unit in units:
                units_by_id[unit.entity_id] = unit

        # Compute per-holder guard coverage and accrue deterministic guard fatigue once per holder.
        holder_coverage: dict[str, float] = {}
        holders_seen: set[str] = set()
        for gid in active_group_ids:
            group = self._groups[gid]
            holder_id = group.current_holder_unit_id
            if holder_id in holders_seen:
                continue
            holders_seen.add(holder_id)
            holder = units_by_id.get(holder_id)
            if holder is None:
                # Standalone update without units list assumes nominal 1.0 coverage.
                holder_coverage[holder_id] = 1.0 if units is None else 0.0
                continue
            holder_coverage[holder_id] = self.guard_coverage_for_unit(holder)
            # Determine maximum effective elapsed time among groups held by this holder
            holder_dt_h = max(
                self._effective_group_dt_hours(self._groups[g_id], dt_h, elapsed_val)
                for g_id in active_group_ids
                if self._groups[g_id].current_holder_unit_id == holder_id
            )
            if holder_dt_h > 0.0 and holder.status is UnitStatus.ACTIVE and self._config.guard_fatigue_per_hour > 0.0:
                self._apply_guard_fatigue(holder, holder_dt_h)

        committed_events: list[Event] = []
        water_env_mult = (
            self._config.hot_weather_water_multiplier
            if temp_c >= self._config.hot_weather_threshold_c
            else 1.0
        )

        for gid in active_group_ids:
            group = self._groups[gid]
            eff_dt_h = self._effective_group_dt_hours(group, dt_h, elapsed_val)
            if eff_dt_h <= 0.0:
                continue

            holder = units_by_id.get(group.current_holder_unit_id)
            if holder is not None and holder.status is UnitStatus.ACTIVE:
                group.position = Position(
                    float(holder.position.easting),
                    float(holder.position.northing),
                    float(holder.position.altitude),
                )

            # 1. Class I ration & water consumption before escape evaluation
            shortfall_fraction = self._consume_class_i_for_group(
                group=group,
                dt_hours=eff_dt_h,
                water_env_mult=water_env_mult,
                stockpile_manager=stockpile_manager,
                timestamp=timestamp,
                event_sink=committed_events,
            )

            # 2. Processing & holding timers (FM 3-63 Ch. 2-3)
            phase_before_escape = group.status
            if group.status == PrisonerStatus.UNPROCESSED:
                group.status = PrisonerStatus.PROCESSING
            if group.status == PrisonerStatus.PROCESSING:
                group.processing_elapsed += eff_dt_h
                if group.processing_elapsed >= self._config.processing_time_hours:
                    excess_h = max(0.0, group.processing_elapsed - self._config.processing_time_hours)
                    group.status = PrisonerStatus.HELD
                    group.holding_elapsed_hours += excess_h
            elif group.status == PrisonerStatus.HELD:
                group.holding_elapsed_hours += eff_dt_h

            # 3. Deterministic continuous-time escape hazard (ModuleId.LOGISTICS)
            coverage = holder_coverage.get(group.current_holder_unit_id, 1.0)
            self._evaluate_group_escape(
                group=group,
                phase_for_hazard=phase_before_escape,
                dt_hours=eff_dt_h,
                guard_coverage=coverage,
                shortfall_fraction=shortfall_fraction,
                timestamp=timestamp,
                event_sink=committed_events,
            )

            # 4. Automatic rearward evacuation when held >= evacuation_delay_hours
            #    and a real same-side operational depot is reachable.
            if (
                self._config.auto_evacuate
                and group.status == PrisonerStatus.HELD
                and group.count > 0
                and group.holding_elapsed_hours >= self._config.evacuation_delay_hours
                and holder is not None
                and holder.status is UnitStatus.ACTIVE
            ):
                depot_id = self._reachable_evacuation_depot(
                    holder_unit_id=group.current_holder_unit_id,
                    capturing_side=group.capturing_side or _unit_side_str(holder),
                    stockpile_manager=stockpile_manager,
                    logistics_runtime=logistics_runtime,
                    enable_supply_network=enable_supply_network,
                )
                if depot_id is not None:
                    destination_id = f"depot:{depot_id}"
                    group.status = PrisonerStatus.EVACUATED
                    group.evacuation_destination_id = destination_id
                    if timestamp is not None:
                        committed_events.append(
                            PrisonerTransferredEvent(
                                timestamp=timestamp,
                                source=ModuleId.LOGISTICS,
                                group_id=group.group_id,
                                destination_id=destination_id,
                                prisoner_count=group.count,
                                from_unit_id=group.current_holder_unit_id,
                                transfer_kind="evacuation",
                            ),
                        )
                    logger.info(
                        "Auto-evacuated POW group %s (%d prisoners) from %s to %s",
                        group.group_id,
                        group.count,
                        group.current_holder_unit_id,
                        destination_id,
                    )

        if committed_events:
            self._publish_events(committed_events, label="prisoner lifecycle update")

    @staticmethod
    def _effective_group_dt_hours(
        group: PrisonerGroup,
        dt_hours: float,
        elapsed_s: float | None,
    ) -> float:
        if elapsed_s is None:
            return dt_hours
        since_capture_s = max(0.0, elapsed_s - group.captured_time_s)
        return min(dt_hours, since_capture_s / 3600.0)

    def _apply_guard_fatigue(self, holder: Unit, dt_hours: float) -> None:
        """Apply deterministic guard-duty fatigue to assigned guard crew members."""
        assigned = self.assigned_guards_for_unit(holder)
        if assigned <= 0 or not holder.personnel:
            return
        # Prefer non-commander effective crew deterministically by (is_commander, member_id)
        candidates = sorted(
            (m for m in holder.personnel if m.is_effective()),
            key=lambda m: (1 if m.role is CrewRole.COMMANDER else 0, m.member_id),
        )
        fatigue_delta = self._config.guard_fatigue_per_hour * dt_hours
        for member in candidates[:assigned]:
            member.fatigue = min(1.0, float(member.fatigue) + fatigue_delta)

    def _consume_class_i_for_group(
        self,
        *,
        group: PrisonerGroup,
        dt_hours: float,
        water_env_mult: float,
        stockpile_manager: Any,
        timestamp: datetime | None,
        event_sink: list[Event],
    ) -> float:
        ration_demand = (
            group.count * self._config.ration_mre_per_prisoner_per_hour * dt_hours
        )
        water_demand = (
            group.count
            * self._config.water_liters_per_prisoner_per_hour
            * water_env_mult
            * dt_hours
        )
        group.cumulative_ration_demand += ration_demand
        group.cumulative_water_demand += water_demand

        if (
            stockpile_manager is None
            or not hasattr(stockpile_manager, "has_unit_inventory")
            or not stockpile_manager.has_unit_inventory(group.current_holder_unit_id)
        ):
            return 0.0

        demand_map: dict[int, dict[str, float]] = {}
        if ration_demand > 0.0:
            demand_map.setdefault(_CLASS_I, {})["ration_mre"] = ration_demand
        if water_demand > 0.0:
            demand_map.setdefault(_CLASS_I, {})["water_potable"] = water_demand
        if not demand_map:
            return 0.0

        require_catalog = getattr(stockpile_manager, "_loader", None) is not None
        shortfalls = stockpile_manager.consume_unit_supplies(
            group.current_holder_unit_id,
            demand_map,
            timestamp=timestamp,
            event_sink=event_sink,
            require_catalog=require_catalog,
        )
        class_i_shortfalls = shortfalls.get(_CLASS_I, {})
        ration_shortfall = float(class_i_shortfalls.get("ration_mre", 0.0))
        water_shortfall = float(class_i_shortfalls.get("water_potable", 0.0))
        ration_consumed = max(0.0, ration_demand - ration_shortfall)
        water_consumed = max(0.0, water_demand - water_shortfall)

        group.cumulative_ration_consumed += ration_consumed
        group.cumulative_water_consumed += water_consumed
        group.cumulative_ration_shortfall += ration_shortfall
        group.cumulative_water_shortfall += water_shortfall

        terms: list[float] = []
        if ration_demand > 0.0:
            terms.append(min(1.0, ration_shortfall / ration_demand))
        if water_demand > 0.0:
            terms.append(min(1.0, water_shortfall / water_demand))
        shortfall_fraction = sum(terms) / len(terms) if terms else 0.0

        if shortfall_fraction > 0.0 and timestamp is not None:
            event_sink.append(
                PrisonerSupplyShortfallEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    group_id=group.group_id,
                    holder_unit_id=group.current_holder_unit_id,
                    ration_shortfall=ration_shortfall,
                    water_shortfall=water_shortfall,
                    shortfall_fraction=shortfall_fraction,
                ),
            )
        return shortfall_fraction

    def _evaluate_group_escape(
        self,
        *,
        group: PrisonerGroup,
        phase_for_hazard: str,
        dt_hours: float,
        guard_coverage: float,
        shortfall_fraction: float,
        timestamp: datetime | None,
        event_sink: list[Event],
    ) -> int:
        if group.count <= 0 or dt_hours <= 0.0 or self._config.base_escape_rate_per_hour <= 0.0:
            return 0
        m_phase = (
            self._config.processing_escape_multiplier
            if phase_for_hazard in (PrisonerStatus.UNPROCESSED, PrisonerStatus.PROCESSING)
            else 1.0
        )
        m_guard = 1.0 + self._config.guard_deficit_escape_multiplier * (1.0 - guard_coverage)
        m_care = 1.0 + self._config.shortfall_escape_multiplier * shortfall_fraction
        hazard_rate = self._config.base_escape_rate_per_hour * m_phase * m_guard * m_care
        p_escape = 1.0 - math.exp(-hazard_rate * dt_hours)
        if p_escape <= 0.0:
            return 0
        p_escape = min(1.0, p_escape)
        escaped = int(self._rng.binomial(group.count, p_escape))
        if escaped <= 0:
            return 0

        if group.held_member_ids:
            keep_count = len(group.held_member_ids) - escaped
            escaping_ids = group.held_member_ids[keep_count:]
            group.held_member_ids = group.held_member_ids[:keep_count]
            group.escaped_member_ids = group.escaped_member_ids + escaping_ids
        group.count -= escaped
        group.escaped_in_custody += escaped
        if group.count == 0:
            group.status = PrisonerStatus.ESCAPED

        if timestamp is not None:
            event_sink.append(
                PrisonerEscapedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    group_id=group.group_id,
                    surrendering_unit_id=group.surrendering_unit_id,
                    holder_unit_id=group.current_holder_unit_id,
                    side_captured=group.side_captured,
                    escaped_count=escaped,
                    remaining_count=group.count,
                    guard_coverage=guard_coverage,
                ),
            )
        logger.info(
            "%d prisoners escaped from %s (held by %s, coverage=%.2f, remaining=%d)",
            escaped,
            group.group_id,
            group.current_holder_unit_id,
            guard_coverage,
            group.count,
        )
        return escaped

    @staticmethod
    def _reachable_evacuation_depot(
        *,
        holder_unit_id: str,
        capturing_side: str,
        stockpile_manager: Any,
        logistics_runtime: Any,
        enable_supply_network: bool,
    ) -> str | None:
        """Return one canonical reachable same-side operational depot ID, or ``None``."""
        if not enable_supply_network or not capturing_side:
            return None
        if logistics_runtime is not None and getattr(logistics_runtime, "enabled", False):
            network = logistics_runtime.supply_network_engine
            stockpile = logistics_runtime.stockpile_manager
            side_depot_nodes = network.list_nodes(side=capturing_side, node_type="DEPOT")
            depot_node_ids = [node.node_id for node in side_depot_nodes]
            if not depot_node_ids:
                return None
            candidates = network.reachable_direct_depot_paths(
                f"unit:{holder_unit_id}",
                depot_node_ids,
            )
            reachable_ids: list[str] = []
            for depot_node_id, _route_path in candidates:
                depot_node = network.get_node(depot_node_id)
                depot_id = depot_node.linked_id
                if not depot_id:
                    continue
                depot = stockpile.get_depot(depot_id)
                if (
                    depot.side == capturing_side
                    and depot.condition > 0.0
                    and depot.throughput_tons_per_hour > 0.0
                ):
                    reachable_ids.append(depot_id)
            if not reachable_ids:
                return None
            return sorted(set(reachable_ids))[0]

        if stockpile_manager is not None and hasattr(stockpile_manager, "list_depots"):
            operational = sorted(
                depot.depot_id
                for depot in stockpile_manager.list_depots(side=capturing_side)
                if depot.condition > 0.0 and depot.throughput_tons_per_hour > 0.0
            )
            if operational:
                return operational[0]
        return None

    # -- Explicit lifecycle transitions: evacuate, transfer, release --

    def evacuate(
        self,
        group_id: str,
        destination_id: str,
        timestamp: datetime | None = None,
    ) -> None:
        """Evacuate an active tactical prisoner group to a rear facility."""
        dest = _require_nonempty_trimmed_str(destination_id, "destination_id")
        if timestamp is not None:
            if not isinstance(timestamp, datetime):
                raise TypeError("timestamp must be a datetime or None")
            if timestamp == datetime.min:
                raise ValueError("evacuate requires an authoritative timestamp, not datetime.min")
        group = self._groups[group_id]
        if not group.in_tactical_custody:
            raise ValueError(
                f"Cannot evacuate POW group {group_id!r} in status {group.status}",
            )
        from_unit_id = group.current_holder_unit_id
        count = group.count
        group.status = PrisonerStatus.EVACUATED
        group.evacuation_destination_id = dest

        if timestamp is not None:
            self._publish_events(
                (
                    PrisonerTransferredEvent(
                        timestamp=timestamp,
                        source=ModuleId.LOGISTICS,
                        group_id=group_id,
                        destination_id=dest,
                        prisoner_count=count,
                        from_unit_id=from_unit_id,
                        transfer_kind="evacuation",
                    ),
                ),
                label="prisoner evacuation",
            )
        logger.info("Evacuated POW group %s (%d) to %s", group_id, count, dest)

    def transfer_custody(
        self,
        group_id: str,
        new_holder_unit: Unit,
        *,
        timestamp: datetime,
    ) -> None:
        """Transfer custody of an active tactical POW group to another active same-side unit."""
        if not isinstance(new_holder_unit, Unit):
            raise TypeError("new_holder_unit must be a Unit")
        if not isinstance(timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if timestamp == datetime.min:
            raise ValueError(
                "transfer_custody requires an authoritative timestamp, not datetime.min",
            )
        group = self._groups[group_id]
        if not group.in_tactical_custody:
            raise ValueError(
                f"Cannot transfer POW group {group_id!r} in status {group.status}",
            )
        if new_holder_unit.status is not UnitStatus.ACTIVE:
            raise ValueError(
                f"Custody recipient {new_holder_unit.entity_id!r} must be ACTIVE",
            )
        if _is_airborne(new_holder_unit) or _is_submerged(new_holder_unit):
            raise ValueError(
                f"Custody recipient {new_holder_unit.entity_id!r} cannot accept physical custody",
            )
        new_side = _unit_side_str(new_holder_unit)
        if group.capturing_side and new_side != group.capturing_side:
            raise ValueError(
                f"Cannot transfer POW group {group_id!r} owned by {group.capturing_side!r} "
                f"to unit on side {new_side!r}",
            )
        if new_side == group.side_captured:
            raise ValueError(
                f"Cannot transfer POW group {group_id!r} to captured side {new_side!r}; "
                "use release() instead",
            )
        if new_holder_unit.entity_id == group.current_holder_unit_id:
            raise ValueError(
                f"POW group {group_id!r} is already held by {new_holder_unit.entity_id!r}",
            )

        previous_holder = group.current_holder_unit_id
        group.current_holder_unit_id = new_holder_unit.entity_id
        group.position = Position(
            float(new_holder_unit.position.easting),
            float(new_holder_unit.position.northing),
            float(new_holder_unit.position.altitude),
        )
        self._publish_events(
            (
                PrisonerTransferredEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    group_id=group_id,
                    destination_id=new_holder_unit.entity_id,
                    prisoner_count=group.count,
                    from_unit_id=previous_holder,
                    transfer_kind="custody_transfer",
                ),
            ),
            label="prisoner custody transfer",
        )
        logger.info(
            "Transferred POW group %s (%d) from %s to %s",
            group_id,
            group.count,
            previous_holder,
            new_holder_unit.entity_id,
        )

    def release(
        self,
        group_id: str,
        *,
        reason: str = "repatriation",
        timestamp: datetime,
    ) -> int:
        """Release or repatriate prisoners in an active or evacuated group (GC III Art. 118)."""
        clean_reason = _require_nonempty_trimmed_str(reason, "reason")
        if not isinstance(timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if timestamp == datetime.min:
            raise ValueError("release requires an authoritative timestamp, not datetime.min")
        group = self._groups[group_id]
        if group.status in (PrisonerStatus.RELEASED, PrisonerStatus.ESCAPED) or group.count <= 0:
            raise ValueError(
                f"Cannot release POW group {group_id!r} in status {group.status} (count={group.count})",
            )

        released_count = group.count
        group.released_count += released_count
        if group.held_member_ids:
            group.released_member_ids = group.released_member_ids + group.held_member_ids
            group.held_member_ids = ()
        group.count = 0
        group.status = PrisonerStatus.RELEASED
        group.release_reason = clean_reason

        self._publish_events(
            (
                PrisonerReleasedEvent(
                    timestamp=timestamp,
                    source=ModuleId.LOGISTICS,
                    group_id=group_id,
                    surrendering_unit_id=group.surrendering_unit_id,
                    holder_unit_id=group.current_holder_unit_id,
                    side_captured=group.side_captured,
                    released_count=released_count,
                    reason=clean_reason,
                ),
            ),
            label="prisoner release",
        )
        logger.info(
            "Released %d prisoners from POW group %s (reason=%s)",
            released_count,
            group_id,
            clean_reason,
        )
        return released_count

    def set_treatment(
        self,
        group_id: str,
        level: int,
        timestamp: datetime | None = None,
    ) -> None:
        """Set treatment level for a prisoner group."""
        validated = int(TreatmentLevel(_require_strict_int(int(level), "level")))
        group = self._groups[group_id]
        group.treatment_level = validated

    def interrogate(
        self,
        group_id: str,
        stress_level: float,
        timestamp: datetime | None = None,
    ) -> InterrogationResult | None:
        """Interrogate a prisoner group on the LOGISTICS RNG stream."""
        stress = _require_finite_float(stress_level, "stress_level", minimum=0.0, maximum=1.0)
        group = self._groups[group_id]
        if group.intelligence_yielded:
            return None

        cfg = self._config
        delay = cfg.interrogation_base_delay_hours / (
            1.0 + stress * cfg.stress_yield_multiplier
        )
        reliability = max(
            0.1, 1.0 - stress * cfg.stress_reliability_penalty,
        )

        yield_prob = 0.3 + stress * 0.4
        if self._rng.random() < yield_prob:
            group.intelligence_yielded = True
            group.interrogation_stress = stress
            return InterrogationResult(
                intelligence_type="tactical",
                reliability=reliability,
                delay_hours=delay,
                value=float(self._rng.uniform(0.3, 1.0)),
            )
        return None

    # -- Queries & Summary --

    def get_group(self, group_id: str) -> PrisonerGroup:
        """Return a prisoner group; raises ``KeyError`` if not found."""
        return self._groups[group_id]

    def total_prisoners(self) -> int:
        """Return total number of prisoners currently in active tactical custody."""
        return sum(
            group.count
            for group in self._groups.values()
            if group.in_tactical_custody
        )

    def total_evacuated_prisoners(self) -> int:
        """Return total prisoners currently held in evacuated rear status."""
        return sum(
            group.count
            for group in self._groups.values()
            if group.status == PrisonerStatus.EVACUATED
        )

    def guards_required(self) -> int:
        """Return total guards required across all holding units with active tactical POWs."""
        by_holder: dict[str, int] = {}
        for group in self._groups.values():
            if group.in_tactical_custody:
                by_holder[group.current_holder_unit_id] = (
                    by_holder.get(group.current_holder_unit_id, 0) + group.count
                )
        ratio = self._config.guard_ratio
        return sum((held + ratio - 1) // ratio for held in by_holder.values() if held > 0)

    def supply_consumption_per_hour(self, *, temperature_c: float = 20.0) -> dict[str, float]:
        """Return catalog-backed hourly Class I consumption for active tactical POWs."""
        temp_c = _require_finite_float(temperature_c, "temperature_c")
        count = self.total_prisoners()
        water_mult = (
            self._config.hot_weather_water_multiplier
            if temp_c >= self._config.hot_weather_threshold_c
            else 1.0
        )
        rations = count * self._config.ration_mre_per_prisoner_per_hour
        water = count * self._config.water_liters_per_prisoner_per_hour * water_mult
        return {
            "ration_mre": rations,
            "food_kg": rations * _MRE_WEIGHT_KG,
            "water_potable": water,
            "water_liters": water,
        }

    def summary(self) -> dict[str, Any]:
        """Return a canonical JSON-safe POW/surrender summary for API and reporting."""
        groups_sorted = [self._groups[gid] for gid in sorted(self._groups)]
        records_sorted = [
            self._surrender_records[uid] for uid in sorted(self._surrender_records)
        ]
        surrendered_by_side: dict[str, int] = {}
        for rec in records_sorted:
            surrendered_by_side[rec.surrendering_side] = (
                surrendered_by_side.get(rec.surrendering_side, 0) + 1
            )
        return {
            "total_surrendered_units": len(records_sorted),
            "surrendered_units_by_side": dict(sorted(surrendered_by_side.items())),
            "total_captured": sum(g.initial_count for g in groups_sorted),
            "active_held": self.total_prisoners(),
            "evacuated": self.total_evacuated_prisoners(),
            "escaped_at_capture": sum(r.personnel_escaped for r in records_sorted),
            "escaped_in_custody": sum(g.escaped_in_custody for g in groups_sorted),
            "released": sum(g.released_count for g in groups_sorted),
            "guards_required": self.guards_required(),
            "cumulative_ration_demand": sum(g.cumulative_ration_demand for g in groups_sorted),
            "cumulative_water_demand": sum(g.cumulative_water_demand for g in groups_sorted),
            "cumulative_ration_consumed": sum(g.cumulative_ration_consumed for g in groups_sorted),
            "cumulative_water_consumed": sum(g.cumulative_water_consumed for g in groups_sorted),
            "cumulative_ration_shortfall": sum(g.cumulative_ration_shortfall for g in groups_sorted),
            "cumulative_water_shortfall": sum(g.cumulative_water_shortfall for g in groups_sorted),
            "surrender_records": [r.to_state() for r in records_sorted],
            "groups": [
                {
                    "group_id": g.group_id,
                    "surrendering_unit_id": g.surrendering_unit_id,
                    "capturing_unit_id": g.capturing_unit_id,
                    "capturing_side": g.capturing_side,
                    "current_holder_unit_id": g.current_holder_unit_id,
                    "side_captured": g.side_captured,
                    "status": str(g.status),
                    "initial_count": g.initial_count,
                    "count": g.count,
                    "escaped_at_capture": g.escaped_at_capture,
                    "escaped_in_custody": g.escaped_in_custody,
                    "released_count": g.released_count,
                    "evacuation_destination_id": g.evacuation_destination_id,
                    "release_reason": g.release_reason,
                    "cumulative_ration_demand": g.cumulative_ration_demand,
                    "cumulative_water_demand": g.cumulative_water_demand,
                    "cumulative_ration_consumed": g.cumulative_ration_consumed,
                    "cumulative_water_consumed": g.cumulative_water_consumed,
                    "cumulative_ration_shortfall": g.cumulative_ration_shortfall,
                    "cumulative_water_shortfall": g.cumulative_water_shortfall,
                }
                for g in groups_sorted
            ],
        }

    # -- Event publishing --

    def _publish_events(
        self,
        events: Sequence[Event],
        *,
        label: str,
    ) -> None:
        errors: list[Exception] = []
        for event in events:
            errors.extend(self._event_bus.publish_collecting(event))
        if errors:
            raise ExceptionGroup(f"{label} subscriber failures", errors)

    # -- TYPED_ATOMIC Checkpoint Protocol (v119, schema_version=2) --

    def get_state(self) -> dict[str, Any]:
        """Serialize complete canonical POW state without an RNG mirror."""
        return {
            "schema_version": _PRISONER_CHECKPOINT_SCHEMA_VERSION,
            "runtime_owned": self._runtime_owned,
            "next_id": int(self._next_id),
            "sim_time_hours": float(self._sim_time_hours),
            "surrender_records": {
                uid: self._surrender_records[uid].to_state()
                for uid in sorted(self._surrender_records)
            },
            "groups": {
                gid: self._groups[gid].to_state()
                for gid in sorted(self._groups)
            },
        }

    def validate_live_bindings(
        self,
        *,
        units: Mapping[str, Unit],
        morale_records: Mapping[str, MoraleStateRecord] | None = None,
        elapsed_s: float | None = None,
        archived_unit_ids: Collection[str] = (),
    ) -> None:
        """Cross-validate live POW/surrender state against roster and MoraleRuntime."""
        self.stage_state(
            self.get_state(),
            expected_units=units,
            expected_morale_records=morale_records,
            expected_elapsed_s=elapsed_s,
            expected_archived_unit_ids=archived_unit_ids,
        )

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_records: Mapping[str, MoraleStateRecord] | None = None,
        expected_elapsed_s: float | None = None,
        expected_archived_unit_ids: Collection[str] = (),
        allow_legacy_state: bool = False,
    ) -> PrisonerRestorePlan:
        """Strictly validate checkpoint state and cross-owner invariants before mutation."""
        if not isinstance(state, Mapping):
            raise ValueError("PrisonerEngine checkpoint state must be a mapping")

        # Bounded standalone v1 compatibility (never admitted on runtime-owned engines)
        if (
            allow_legacy_state
            and not self._runtime_owned
            and "schema_version" not in state
            and set(state) == {"next_id", "groups"}
        ):
            return self._stage_legacy_standalone_state(state)

        if set(state) != _TOP_LEVEL_STATE_KEYS:
            raise ValueError(
                "PrisonerEngine checkpoint state has invalid key topology",
            )
        schema_version = _require_strict_int(
            state["schema_version"],
            "prisoner_engine.schema_version",
        )
        if schema_version != _PRISONER_CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported prisoner_engine schema_version {schema_version!r}; "
                f"expected {_PRISONER_CHECKPOINT_SCHEMA_VERSION}",
            )
        runtime_owned = _require_strict_bool(
            state["runtime_owned"],
            "prisoner_engine.runtime_owned",
        )
        if runtime_owned != self._runtime_owned:
            raise ValueError(
                f"Checkpoint prisoner_engine.runtime_owned={runtime_owned!r} disagrees "
                f"with target runtime_owned={self._runtime_owned!r}",
            )
        next_id = _require_strict_int(
            state["next_id"],
            "prisoner_engine.next_id",
            minimum=0,
        )
        sim_time_hours = _require_finite_float(
            state["sim_time_hours"],
            "prisoner_engine.sim_time_hours",
            minimum=0.0,
        )
        if expected_elapsed_s is not None:
            elapsed_val = _require_finite_float(
                expected_elapsed_s,
                "expected_elapsed_s",
                minimum=0.0,
            )
            if sim_time_hours > elapsed_val / 3600.0 + 1e-6:
                raise ValueError(
                    "prisoner_engine.sim_time_hours exceeds checkpoint elapsed time",
                )
        else:
            elapsed_val = None

        raw_records = state["surrender_records"]
        raw_groups = state["groups"]
        if not isinstance(raw_records, Mapping) or not isinstance(raw_groups, Mapping):
            raise ValueError(
                "prisoner_engine.surrender_records and groups must be mappings",
            )

        staged_groups: dict[str, dict[str, Any]] = {}
        max_group_ordinal = 0
        for gid in sorted(raw_groups):
            _require_nonempty_trimmed_str(gid, "prisoner_engine group key")
            raw_g = raw_groups[gid]
            parsed_g = self._parse_group_state(gid, raw_g, elapsed_s=elapsed_val)
            staged_groups[gid] = parsed_g
            if gid.startswith("pow_"):
                suffix = gid[4:]
                if suffix.isdigit():
                    max_group_ordinal = max(max_group_ordinal, int(suffix))
        if next_id < max_group_ordinal:
            raise ValueError(
                f"prisoner_engine.next_id ({next_id}) precedes existing group ordinal "
                f"({max_group_ordinal})",
            )

        staged_records: dict[str, SurrenderRecord] = {}
        claimed_groups: set[str] = set()
        for uid in sorted(raw_records):
            _require_nonempty_trimmed_str(uid, "prisoner_engine surrender_records key")
            raw_r = raw_records[uid]
            rec = self._parse_surrender_record(uid, raw_r, elapsed_s=elapsed_val)
            if rec.prisoner_group_id:
                if rec.prisoner_group_id in claimed_groups:
                    raise ValueError(
                        f"Multiple surrender records claim prisoner group {rec.prisoner_group_id!r}",
                    )
                claimed_groups.add(rec.prisoner_group_id)
                if rec.prisoner_group_id not in staged_groups:
                    raise ValueError(
                        f"Surrender record {uid!r} references missing prisoner group "
                        f"{rec.prisoner_group_id!r}",
                    )
                g_state = staged_groups[rec.prisoner_group_id]
                if (
                    g_state["surrendering_unit_id"] != rec.surrendering_unit_id
                    or g_state["capturing_unit_id"] != rec.capturing_unit_id
                    or g_state["capturing_side"] != rec.capturing_side
                    or g_state["side_captured"] != rec.surrendering_side
                    or g_state["initial_count"] != rec.personnel_surrendered
                    or g_state["escaped_at_capture"] != rec.personnel_escaped
                    or not math.isclose(
                        g_state["captured_time_s"],
                        rec.surrender_time_s,
                        rel_tol=1e-12,
                        abs_tol=1e-9,
                    )
                ):
                    raise ValueError(
                        f"Surrender record {uid!r} disagrees with prisoner group "
                        f"{rec.prisoner_group_id!r}",
                    )
                if (
                    len(g_state["held_member_ids"]) != g_state["count"]
                    or len(g_state["escaped_member_ids"]) != g_state["escaped_in_custody"]
                    or len(g_state["released_member_ids"]) != g_state["released_count"]
                ):
                    raise ValueError(
                        f"Prisoner group {rec.prisoner_group_id!r} member ID lengths disagree with counts",
                    )
                group_members = set(g_state["held_member_ids"]) | set(
                    g_state["escaped_member_ids"],
                ) | set(g_state["released_member_ids"])
                if group_members != set(rec.captured_member_ids):
                    raise ValueError(
                        f"Prisoner group {rec.prisoner_group_id!r} member IDs disagree "
                        f"with surrender record {uid!r}",
                    )
            staged_records[uid] = rec

        if runtime_owned:
            for gid, g_state in staged_groups.items():
                surr_uid = g_state["surrendering_unit_id"]
                if not surr_uid or surr_uid not in staged_records:
                    raise ValueError(
                        f"Runtime-owned prisoner group {gid!r} lacks a matching surrender record",
                    )
                if staged_records[surr_uid].prisoner_group_id != gid:
                    raise ValueError(
                        f"Runtime-owned prisoner group {gid!r} is not linked by "
                        f"surrender record {surr_uid!r}",
                    )

        # Cross-validate against live/prospective roster and MoraleRuntime
        archived_set = set(expected_archived_unit_ids)
        if expected_units is not None:
            for uid, rec in staged_records.items():
                if uid in archived_set:
                    raise ValueError(
                        f"Surrendered unit {uid!r} cannot be an archived aggregate constituent",
                    )
                if uid not in expected_units:
                    raise ValueError(
                        f"Surrender record references unknown unit {uid!r}",
                    )
                surr_unit = expected_units[uid]
                if _unit_side_str(surr_unit) != rec.surrendering_side:
                    raise ValueError(
                        f"Surrender record side {rec.surrendering_side!r} disagrees with "
                        f"unit {uid!r} side {_unit_side_str(surr_unit)!r}",
                    )
                if surr_unit.status not in (UnitStatus.SURRENDERED, UnitStatus.DESTROYED):
                    raise ValueError(
                        f"Surrender record unit {uid!r} has incompatible status "
                        f"{surr_unit.status.name}",
                    )
                if surr_unit.personnel:
                    unit_member_ids = {m.member_id for m in surr_unit.personnel}
                    if rec.living_personnel_count > len(surr_unit.personnel):
                        raise ValueError(
                            f"Surrender record living_personnel_count ({rec.living_personnel_count}) "
                            f"exceeds unit {uid!r} personnel ({len(surr_unit.personnel)})",
                        )
                    if not set(rec.captured_member_ids).issubset(unit_member_ids):
                        raise ValueError(
                            f"Surrender record captured_member_ids contain unknown members "
                            f"for unit {uid!r}",
                        )
                    if not set(rec.escaped_member_ids).issubset(unit_member_ids):
                        raise ValueError(
                            f"Surrender record escaped_member_ids contain unknown members "
                            f"for unit {uid!r}",
                        )
                elif rec.living_personnel_count > 0:
                    raise ValueError(
                        f"Surrender record claims {rec.living_personnel_count} personnel for "
                        f"empty-personnel unit {uid!r}",
                    )

                if rec.capturing_unit_id in archived_set:
                    raise ValueError(
                        f"Capturing unit {rec.capturing_unit_id!r} cannot be archived",
                    )
                if rec.capturing_unit_id not in expected_units:
                    raise ValueError(
                        f"Surrender record references unknown capturing unit "
                        f"{rec.capturing_unit_id!r}",
                    )
                captor_unit = expected_units[rec.capturing_unit_id]
                if _unit_side_str(captor_unit) != rec.capturing_side:
                    raise ValueError(
                        f"Surrender record capturing_side {rec.capturing_side!r} disagrees "
                        f"with captor {rec.capturing_unit_id!r} side {_unit_side_str(captor_unit)!r}",
                    )

                if expected_morale_records is not None:
                    morale_rec = expected_morale_records.get(uid)
                    if morale_rec is None or morale_rec.current_state is not MoraleState.SURRENDERED:
                        raise ValueError(
                            f"Surrender record unit {uid!r} does not have MoraleState.SURRENDERED",
                        )
                    if (
                        morale_rec.last_transition_time_s is None
                        or not math.isclose(
                            morale_rec.last_transition_time_s,
                            rec.surrender_time_s,
                            rel_tol=1e-12,
                            abs_tol=1e-9,
                        )
                    ):
                        raise ValueError(
                            f"Surrender record time ({rec.surrender_time_s}) disagrees with "
                            f"MoraleRuntime last_transition_time_s "
                            f"({morale_rec.last_transition_time_s}) for {uid!r}",
                        )

            for gid, g_state in staged_groups.items():
                holder_id = g_state["current_holder_unit_id"]
                if holder_id in archived_set:
                    raise ValueError(
                        f"Prisoner group {gid!r} holder {holder_id!r} cannot be archived",
                    )
                if holder_id not in expected_units:
                    raise ValueError(
                        f"Prisoner group {gid!r} references unknown holder unit {holder_id!r}",
                    )
                holder_unit = expected_units[holder_id]
                if g_state["capturing_side"] and _unit_side_str(holder_unit) != g_state["capturing_side"]:
                    raise ValueError(
                        f"Prisoner group {gid!r} holder {holder_id!r} side "
                        f"{_unit_side_str(holder_unit)!r} disagrees with capturing_side "
                        f"{g_state['capturing_side']!r}",
                    )

        return PrisonerRestorePlan(
            owner_token=self._owner_token,
            runtime_owned=runtime_owned,
            next_id=next_id,
            sim_time_hours=sim_time_hours,
            surrender_records=tuple(
                (uid, staged_records[uid]) for uid in sorted(staged_records)
            ),
            groups=tuple(
                (gid, copy.deepcopy(staged_groups[gid])) for gid in sorted(staged_groups)
            ),
        )

    def _stage_legacy_standalone_state(
        self,
        state: Mapping[str, Any],
    ) -> PrisonerRestorePlan:
        next_id = _require_strict_int(state["next_id"], "next_id", minimum=0)
        raw_groups = state["groups"]
        if not isinstance(raw_groups, Mapping):
            raise ValueError("legacy groups must be a mapping")
        staged_groups: dict[str, dict[str, Any]] = {}
        for gid in sorted(raw_groups):
            gd = raw_groups[gid]
            if not isinstance(gd, Mapping):
                raise ValueError(f"legacy group {gid!r} must be a mapping")
            pos = gd["position"]
            if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                raise ValueError(f"legacy group {gid!r} position must have 3 coordinates")
            group = PrisonerGroup(
                group_id=_require_nonempty_trimmed_str(gd["group_id"], "group_id"),
                count=_require_strict_int(gd["count"], "count", minimum=0),
                capturing_unit_id=_require_nonempty_trimmed_str(
                    gd["capturing_unit_id"],
                    "capturing_unit_id",
                ),
                position=Position(float(pos[0]), float(pos[1]), float(pos[2])),
                side_captured=_require_nonempty_trimmed_str(
                    gd["side_captured"],
                    "side_captured",
                ),
                status=str(gd["status"]),
                processing_elapsed=float(gd.get("processing_elapsed", 0.0)),
                treatment_level=int(gd.get("treatment_level", 0)),
                interrogation_stress=float(gd.get("interrogation_stress", 0.0)),
                intelligence_yielded=bool(gd.get("intelligence_yielded", False)),
            )
            if group.group_id != gid:
                raise ValueError(f"legacy group key/id mismatch for {gid!r}")
            staged_groups[gid] = group.to_state()
        return PrisonerRestorePlan(
            owner_token=self._owner_token,
            runtime_owned=False,
            next_id=next_id,
            sim_time_hours=0.0,
            surrender_records=(),
            groups=tuple((gid, staged_groups[gid]) for gid in sorted(staged_groups)),
        )

    @staticmethod
    def _parse_surrender_record(
        uid: str,
        raw: Any,
        *,
        elapsed_s: float | None,
    ) -> SurrenderRecord:
        if not isinstance(raw, Mapping) or set(raw) != _SURRENDER_RECORD_KEYS:
            raise ValueError(f"Surrender record {uid!r} has invalid key topology")
        surr_uid = _require_nonempty_trimmed_str(
            raw["surrendering_unit_id"],
            f"surrender_records[{uid!r}].surrendering_unit_id",
        )
        if surr_uid != uid:
            raise ValueError(f"Surrender record key/id mismatch for {uid!r}")
        surr_side = _require_nonempty_trimmed_str(
            raw["surrendering_side"],
            f"surrender_records[{uid!r}].surrendering_side",
        )
        captor_uid = _require_nonempty_trimmed_str(
            raw["capturing_unit_id"],
            f"surrender_records[{uid!r}].capturing_unit_id",
        )
        captor_side = _require_nonempty_trimmed_str(
            raw["capturing_side"],
            f"surrender_records[{uid!r}].capturing_side",
        )
        if captor_uid == surr_uid:
            raise ValueError(f"Surrender record {uid!r} cannot self-capture")
        if captor_side == surr_side:
            raise ValueError(f"Surrender record {uid!r} cannot capture own side")
        surr_time = _require_finite_float(
            raw["surrender_time_s"],
            f"surrender_records[{uid!r}].surrender_time_s",
            minimum=0.0,
        )
        if elapsed_s is not None and surr_time > elapsed_s + 1e-6:
            raise ValueError(
                f"Surrender record {uid!r} surrender_time_s exceeds checkpoint elapsed time",
            )
        living = _require_strict_int(
            raw["living_personnel_count"],
            f"surrender_records[{uid!r}].living_personnel_count",
            minimum=0,
        )
        surrendered = _require_strict_int(
            raw["personnel_surrendered"],
            f"surrender_records[{uid!r}].personnel_surrendered",
            minimum=0,
        )
        escaped = _require_strict_int(
            raw["personnel_escaped"],
            f"surrender_records[{uid!r}].personnel_escaped",
            minimum=0,
        )
        if surrendered + escaped != living:
            raise ValueError(
                f"Surrender record {uid!r} personnel conservation violated: "
                f"{surrendered} + {escaped} != {living}",
            )
        captured_ids = _require_member_id_tuple(
            raw["captured_member_ids"],
            f"surrender_records[{uid!r}].captured_member_ids",
        )
        escaped_ids = _require_member_id_tuple(
            raw["escaped_member_ids"],
            f"surrender_records[{uid!r}].escaped_member_ids",
        )
        if set(captured_ids) & set(escaped_ids):
            raise ValueError(
                f"Surrender record {uid!r} member IDs overlap between captured and escaped",
            )
        if len(captured_ids) != surrendered:
            raise ValueError(
                f"Surrender record {uid!r} captured_member_ids length disagrees with personnel_surrendered",
            )
        if len(escaped_ids) != escaped:
            raise ValueError(
                f"Surrender record {uid!r} escaped_member_ids length disagrees with personnel_escaped",
            )
        group_id = _require_trimmed_str(
            raw["prisoner_group_id"],
            f"surrender_records[{uid!r}].prisoner_group_id",
        )
        if surrendered > 0 and not group_id:
            raise ValueError(
                f"Surrender record {uid!r} has {surrendered} surrendered personnel without prisoner_group_id",
            )
        if surrendered == 0 and group_id:
            raise ValueError(
                f"Surrender record {uid!r} has zero surrendered personnel but declares group {group_id!r}",
            )
        return SurrenderRecord(
            surrendering_unit_id=surr_uid,
            surrendering_side=surr_side,
            capturing_unit_id=captor_uid,
            capturing_side=captor_side,
            surrender_time_s=surr_time,
            living_personnel_count=living,
            personnel_surrendered=surrendered,
            personnel_escaped=escaped,
            captured_member_ids=captured_ids,
            escaped_member_ids=escaped_ids,
            prisoner_group_id=group_id,
        )

    @staticmethod
    def _parse_group_state(
        gid: str,
        raw: Any,
        *,
        elapsed_s: float | None,
    ) -> dict[str, Any]:
        if not isinstance(raw, Mapping) or set(raw) != _GROUP_STATE_KEYS:
            raise ValueError(f"Prisoner group {gid!r} has invalid key topology")
        group_id = _require_nonempty_trimmed_str(raw["group_id"], f"groups[{gid!r}].group_id")
        if group_id != gid:
            raise ValueError(f"Prisoner group key/id mismatch for {gid!r}")
        surr_uid = _require_trimmed_str(
            raw["surrendering_unit_id"],
            f"groups[{gid!r}].surrendering_unit_id",
        )
        captor_uid = _require_nonempty_trimmed_str(
            raw["capturing_unit_id"],
            f"groups[{gid!r}].capturing_unit_id",
        )
        captor_side = _require_trimmed_str(
            raw["capturing_side"],
            f"groups[{gid!r}].capturing_side",
        )
        holder_uid = _require_nonempty_trimmed_str(
            raw["current_holder_unit_id"],
            f"groups[{gid!r}].current_holder_unit_id",
        )
        side_captured = _require_nonempty_trimmed_str(
            raw["side_captured"],
            f"groups[{gid!r}].side_captured",
        )
        if captor_side and captor_side == side_captured:
            raise ValueError(f"Prisoner group {gid!r} capturing_side equals side_captured")

        raw_pos = raw["position"]
        if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
            raise ValueError(f"Prisoner group {gid!r} position must have 3 coordinates")
        pos = [
            _require_finite_float(raw_pos[0], f"groups[{gid!r}].position[0]"),
            _require_finite_float(raw_pos[1], f"groups[{gid!r}].position[1]"),
            _require_finite_float(raw_pos[2], f"groups[{gid!r}].position[2]"),
        ]

        initial_count = _require_strict_int(
            raw["initial_count"],
            f"groups[{gid!r}].initial_count",
            minimum=1,
        )
        count = _require_strict_int(raw["count"], f"groups[{gid!r}].count", minimum=0)
        escaped_at_capture = _require_strict_int(
            raw["escaped_at_capture"],
            f"groups[{gid!r}].escaped_at_capture",
            minimum=0,
        )
        escaped_in_custody = _require_strict_int(
            raw["escaped_in_custody"],
            f"groups[{gid!r}].escaped_in_custody",
            minimum=0,
        )
        released_count = _require_strict_int(
            raw["released_count"],
            f"groups[{gid!r}].released_count",
            minimum=0,
        )
        if count + escaped_in_custody + released_count != initial_count:
            raise ValueError(
                f"Prisoner group {gid!r} personnel conservation violated: "
                f"{count} + {escaped_in_custody} + {released_count} != {initial_count}",
            )

        held_ids = _require_member_id_tuple(
            raw["held_member_ids"],
            f"groups[{gid!r}].held_member_ids",
        )
        escaped_ids = _require_member_id_tuple(
            raw["escaped_member_ids"],
            f"groups[{gid!r}].escaped_member_ids",
        )
        released_ids = _require_member_id_tuple(
            raw["released_member_ids"],
            f"groups[{gid!r}].released_member_ids",
        )
        if (
            (set(held_ids) & set(escaped_ids))
            or (set(held_ids) & set(released_ids))
            or (set(escaped_ids) & set(released_ids))
        ):
            raise ValueError(f"Prisoner group {gid!r} member ID partitions overlap")
        if held_ids or escaped_ids or released_ids:
            if (
                len(held_ids) != count
                or len(escaped_ids) != escaped_in_custody
                or len(released_ids) != released_count
            ):
                raise ValueError(
                    f"Prisoner group {gid!r} member ID lengths disagree with counts",
                )

        raw_status = raw["status"]
        if not isinstance(raw_status, str) or raw_status not in PrisonerStatus._value2member_map_:
            raise ValueError(f"Prisoner group {gid!r} has unknown status {raw_status!r}")
        status = PrisonerStatus(raw_status)

        captured_time_s = _require_finite_float(
            raw["captured_time_s"],
            f"groups[{gid!r}].captured_time_s",
            minimum=0.0,
        )
        if elapsed_s is not None and captured_time_s > elapsed_s + 1e-6:
            raise ValueError(
                f"Prisoner group {gid!r} captured_time_s exceeds checkpoint elapsed time",
            )
        processing_elapsed = _require_finite_float(
            raw["processing_elapsed"],
            f"groups[{gid!r}].processing_elapsed",
            minimum=0.0,
        )
        holding_elapsed = _require_finite_float(
            raw["holding_elapsed_hours"],
            f"groups[{gid!r}].holding_elapsed_hours",
            minimum=0.0,
        )
        evac_dest = _require_trimmed_str(
            raw["evacuation_destination_id"],
            f"groups[{gid!r}].evacuation_destination_id",
        )
        release_reason = _require_trimmed_str(
            raw["release_reason"],
            f"groups[{gid!r}].release_reason",
        )

        # Status-specific invariants
        if status is PrisonerStatus.UNPROCESSED:
            if count <= 0 or processing_elapsed != 0.0 or holding_elapsed != 0.0 or evac_dest or release_reason:
                raise ValueError(f"Prisoner group {gid!r} UNPROCESSED invariants violated")
        elif status is PrisonerStatus.PROCESSING:
            if count <= 0 or holding_elapsed != 0.0 or evac_dest or release_reason:
                raise ValueError(f"Prisoner group {gid!r} PROCESSING invariants violated")
        elif status is PrisonerStatus.HELD:
            if count <= 0 or evac_dest or release_reason:
                raise ValueError(f"Prisoner group {gid!r} HELD invariants violated")
        elif status is PrisonerStatus.EVACUATED:
            if count <= 0 or not evac_dest or release_reason:
                raise ValueError(f"Prisoner group {gid!r} EVACUATED invariants violated")
        elif status is PrisonerStatus.RELEASED:
            if count != 0 or released_count <= 0 or not release_reason:
                raise ValueError(f"Prisoner group {gid!r} RELEASED invariants violated")
        elif status is PrisonerStatus.ESCAPED:
            if count != 0 or escaped_in_custody <= 0 or released_count != 0 or release_reason:
                raise ValueError(f"Prisoner group {gid!r} ESCAPED invariants violated")

        treatment_raw = _require_strict_int(
            raw["treatment_level"],
            f"groups[{gid!r}].treatment_level",
        )
        try:
            treatment = int(TreatmentLevel(treatment_raw))
        except ValueError as exc:
            raise ValueError(
                f"Prisoner group {gid!r} has unknown treatment_level {treatment_raw!r}",
            ) from exc
        stress = _require_finite_float(
            raw["interrogation_stress"],
            f"groups[{gid!r}].interrogation_stress",
            minimum=0.0,
            maximum=1.0,
        )
        intel = _require_strict_bool(
            raw["intelligence_yielded"],
            f"groups[{gid!r}].intelligence_yielded",
        )

        ration_demand = _require_finite_float(
            raw["cumulative_ration_demand"],
            f"groups[{gid!r}].cumulative_ration_demand",
            minimum=0.0,
        )
        water_demand = _require_finite_float(
            raw["cumulative_water_demand"],
            f"groups[{gid!r}].cumulative_water_demand",
            minimum=0.0,
        )
        ration_consumed = _require_finite_float(
            raw["cumulative_ration_consumed"],
            f"groups[{gid!r}].cumulative_ration_consumed",
            minimum=0.0,
        )
        water_consumed = _require_finite_float(
            raw["cumulative_water_consumed"],
            f"groups[{gid!r}].cumulative_water_consumed",
            minimum=0.0,
        )
        ration_shortfall = _require_finite_float(
            raw["cumulative_ration_shortfall"],
            f"groups[{gid!r}].cumulative_ration_shortfall",
            minimum=0.0,
        )
        water_shortfall = _require_finite_float(
            raw["cumulative_water_shortfall"],
            f"groups[{gid!r}].cumulative_water_shortfall",
            minimum=0.0,
        )
        if ration_consumed + ration_shortfall > ration_demand + 1e-6:
            raise ValueError(
                f"Prisoner group {gid!r} ration consumed+shortfall exceeds demand",
            )
        if water_consumed + water_shortfall > water_demand + 1e-6:
            raise ValueError(
                f"Prisoner group {gid!r} water consumed+shortfall exceeds demand",
            )

        return {
            "group_id": group_id,
            "surrendering_unit_id": surr_uid,
            "capturing_unit_id": captor_uid,
            "capturing_side": captor_side,
            "current_holder_unit_id": holder_uid,
            "side_captured": side_captured,
            "position": pos,
            "initial_count": initial_count,
            "count": count,
            "escaped_at_capture": escaped_at_capture,
            "escaped_in_custody": escaped_in_custody,
            "released_count": released_count,
            "held_member_ids": list(held_ids),
            "escaped_member_ids": list(escaped_ids),
            "released_member_ids": list(released_ids),
            "status": str(status),
            "captured_time_s": captured_time_s,
            "processing_elapsed": processing_elapsed,
            "holding_elapsed_hours": holding_elapsed,
            "evacuation_destination_id": evac_dest,
            "release_reason": release_reason,
            "treatment_level": treatment,
            "interrogation_stress": stress,
            "intelligence_yielded": intel,
            "cumulative_ration_demand": ration_demand,
            "cumulative_water_demand": water_demand,
            "cumulative_ration_consumed": ration_consumed,
            "cumulative_water_consumed": water_consumed,
            "cumulative_ration_shortfall": ration_shortfall,
            "cumulative_water_shortfall": water_shortfall,
        }

    def commit_state(self, plan: PrisonerRestorePlan) -> None:
        """Atomically commit a validated checkpoint restore plan in place."""
        if not isinstance(plan, PrisonerRestorePlan):
            raise TypeError("plan must be a PrisonerRestorePlan")
        if plan.owner_token is not self._owner_token:
            raise ValueError("PrisonerRestorePlan belongs to another PrisonerEngine")
        if plan.runtime_owned != self._runtime_owned:
            raise ValueError("PrisonerRestorePlan runtime_owned disagrees with owner")

        new_records = {uid: rec for uid, rec in plan.surrender_records}
        new_groups: dict[str, PrisonerGroup] = {}
        for gid, gd in plan.groups:
            pos = gd["position"]
            new_groups[gid] = PrisonerGroup(
                group_id=gd["group_id"],
                count=gd["count"],
                capturing_unit_id=gd["capturing_unit_id"],
                position=Position(float(pos[0]), float(pos[1]), float(pos[2])),
                side_captured=gd["side_captured"],
                status=gd["status"],
                processing_elapsed=gd["processing_elapsed"],
                treatment_level=gd["treatment_level"],
                interrogation_stress=gd["interrogation_stress"],
                intelligence_yielded=gd["intelligence_yielded"],
                surrendering_unit_id=gd["surrendering_unit_id"],
                capturing_side=gd["capturing_side"],
                current_holder_unit_id=gd["current_holder_unit_id"],
                initial_count=gd["initial_count"],
                escaped_at_capture=gd["escaped_at_capture"],
                escaped_in_custody=gd["escaped_in_custody"],
                released_count=gd["released_count"],
                held_member_ids=tuple(gd["held_member_ids"]),
                escaped_member_ids=tuple(gd["escaped_member_ids"]),
                released_member_ids=tuple(gd["released_member_ids"]),
                captured_time_s=gd["captured_time_s"],
                holding_elapsed_hours=gd["holding_elapsed_hours"],
                evacuation_destination_id=gd["evacuation_destination_id"],
                release_reason=gd["release_reason"],
                cumulative_ration_demand=gd["cumulative_ration_demand"],
                cumulative_water_demand=gd["cumulative_water_demand"],
                cumulative_ration_consumed=gd["cumulative_ration_consumed"],
                cumulative_water_consumed=gd["cumulative_water_consumed"],
                cumulative_ration_shortfall=gd["cumulative_ration_shortfall"],
                cumulative_water_shortfall=gd["cumulative_water_shortfall"],
            )

        self._next_id = plan.next_id
        self._sim_time_hours = plan.sim_time_hours
        self._surrender_records.clear()
        self._surrender_records.update(new_records)
        self._groups.clear()
        self._groups.update(new_groups)

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_records: Mapping[str, MoraleStateRecord] | None = None,
        expected_elapsed_s: float | None = None,
        expected_archived_unit_ids: Collection[str] = (),
        allow_legacy_state: bool = False,
    ) -> None:
        """Validate and atomically restore POW state."""
        plan = self.stage_state(
            state,
            expected_units=expected_units,
            expected_morale_records=expected_morale_records,
            expected_elapsed_s=expected_elapsed_s,
            expected_archived_unit_ids=expected_archived_unit_ids,
            allow_legacy_state=allow_legacy_state,
        )
        self.commit_state(plan)


__all__ = [
    "InterrogationResult",
    "PrisonerConfig",
    "PrisonerEngine",
    "PrisonerGroup",
    "PrisonerRestorePlan",
    "PrisonerStatus",
    "SurrenderRecord",
    "SurrenderTransactionResult",
    "TreatmentLevel",
    "select_capturing_unit",
    "unit_can_capture",
]
