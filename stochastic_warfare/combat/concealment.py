"""Typed, non-morale guerrilla concealment and disengagement lifecycle owner.

Implements Phase 119 / REM-032 per ``docs/specs/guerrilla-concealment-lifecycle.md``.
Concealment is explicitly separated from morale collapse: blending into a
civilian population never mutates :class:`MoraleRuntime`, never writes
``UnitStatus.ROUTING``, and never silently removes a unit from ``units_by_side``.

Authoritative doctrine & quantitative foundations
--------------------------------------------------
- U.S. Army / USMC FM 3-24 / MCWP 3-33.5 (*Insurgencies and Countering
  Insurgencies*, May 2014, Ch. 4–5 & 7): insurgents blend into populated areas
  to break decisive contact, cede overt control, and reconstitute.
- Joint Chiefs of Staff JP 3-24 (*Counterinsurgency*, April 2018, Ch. II–III):
  population sanctuaries, reconstitution, and COIN population screening.
- UN Statistical Commission (March 2020), *Degree of Urbanisation* (Level 1):
  semi-dense populated cluster >= 300 people/km²; dense urban core >= 1,500 people/km².
- J. T. Quinlivan (*Parameters* 25(4):59–69, 1995; RAND): 20 security personnel
  per 1,000 residents reference force density for population screening.
- B. O. Koopman (*Search and Screening*, 1946/1980) & A. R. Washburn (*Search
  and Detection*, 2002): tick-size-invariant continuous-time exponential search
  discovery hazard ``P(dt) = -expm1(-lambda * dt_hours)``.
"""

from __future__ import annotations

import enum
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import PersonnelManager
from stochastic_warfare.terrain.population import (
    Disposition,
    PopulationManager,
    PopulationQueryResult,
)

logger = get_logger(__name__)

GUERRILLA_UNIT_TYPE_KEYWORDS: tuple[str, ...] = (
    "insurgent",
    "militia",
    "guerrilla",
)

_ALLOWED_CONCEALMENT_CAUSES: frozenset[str] = frozenset(
    {
        "blended_into_population",
        "blend_failed",
        "reconstituted_re_emergence",
        "coin_screening_discovery",
        "catastrophic_dispersal",
        "unit_incapacitated",
    }
)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class ConcealmentState(str, enum.Enum):
    """Typed non-morale guerrilla concealment lifecycle state."""

    ACTIVE = "active"
    CONCEALED = "concealed"
    RE_EMERGED = "re_emerged"
    DISCOVERED = "discovered"
    DISPERSED = "dispersed"


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _require_finite_float(
    value: Any,
    *,
    field_name: str,
    minimum: float | None = None,
    maximum: float | None = None,
    min_exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{field_name} must be a finite number")
    if minimum is not None:
        if min_exclusive and parsed <= minimum:
            raise ValueError(f"{field_name} must be strictly greater than {minimum:g}")
        if not min_exclusive and parsed < minimum:
            raise ValueError(f"{field_name} must be at least {minimum:g}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field_name} must be at most {maximum:g}")
    return parsed


def _require_trimmed_str(value: Any, *, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty trimmed string")
    return value


def _unit_side_str(unit: Unit) -> str:
    side = unit.side
    return side if isinstance(side, str) else side.value


def is_guerrilla_unit_type(unit_type: str) -> bool:
    """Return whether *unit_type* identifies an irregular/guerrilla force."""
    lowered = unit_type.lower()
    return any(keyword in lowered for keyword in GUERRILLA_UNIT_TYPE_KEYWORDS)


# ---------------------------------------------------------------------------
# Strict Typed Configuration
# ---------------------------------------------------------------------------


class GuerrillaConcealmentConfig(BaseModel):
    """Strict configuration for non-morale guerrilla population concealment."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    enabled: StrictBool = False
    disengage_threshold: float = 0.30
    base_blend_probability: float = 0.70
    min_population_density_per_km2: float = 300.0
    saturation_population_density_per_km2: float = 1500.0
    friendly_disposition_blend_multiplier: float = 0.70
    neutral_disposition_blend_multiplier: float = 1.00
    hostile_disposition_blend_multiplier: float = 1.15
    min_concealment_duration_s: float = 600.0
    max_concealment_duration_s: float = 3600.0
    re_emergence_safe_enemy_distance_m: float = 1500.0
    screening_radius_m: float = 500.0
    screening_base_hazard_per_hour: float = 0.35
    screening_force_density_reference_per_1000: float = 20.0
    friendly_disposition_screening_multiplier: float = 1.50
    neutral_disposition_screening_multiplier: float = 1.00
    hostile_disposition_screening_multiplier: float = 0.50
    discovery_exposure_duration_s: float = 120.0
    blend_retry_cooldown_s: float = 60.0
    re_emergence_blend_cooldown_s: float = 300.0
    discovery_blend_cooldown_s: float = 300.0
    max_concealment_cycles: StrictInt = Field(default=3, ge=1)
    dispersal_casualty_threshold: float = 0.70

    @field_validator(
        "disengage_threshold",
        "base_blend_probability",
        mode="before",
    )
    @classmethod
    def _unit_interval(cls, value: Any, info: Any) -> float:
        return _require_finite_float(
            value,
            field_name=str(info.field_name),
            minimum=0.0,
            maximum=1.0,
        )

    @field_validator("dispersal_casualty_threshold", mode="before")
    @classmethod
    def _positive_unit_interval(cls, value: Any) -> float:
        return _require_finite_float(
            value,
            field_name="dispersal_casualty_threshold",
            minimum=0.0,
            maximum=1.0,
            min_exclusive=True,
        )

    @field_validator(
        "min_population_density_per_km2",
        "saturation_population_density_per_km2",
        "min_concealment_duration_s",
        "max_concealment_duration_s",
        "screening_radius_m",
        "screening_force_density_reference_per_1000",
        mode="before",
    )
    @classmethod
    def _strictly_positive_float(cls, value: Any, info: Any) -> float:
        return _require_finite_float(
            value,
            field_name=str(info.field_name),
            minimum=0.0,
            min_exclusive=True,
        )

    @field_validator(
        "friendly_disposition_blend_multiplier",
        "neutral_disposition_blend_multiplier",
        "hostile_disposition_blend_multiplier",
        "re_emergence_safe_enemy_distance_m",
        "screening_base_hazard_per_hour",
        "friendly_disposition_screening_multiplier",
        "neutral_disposition_screening_multiplier",
        "hostile_disposition_screening_multiplier",
        "discovery_exposure_duration_s",
        "blend_retry_cooldown_s",
        "re_emergence_blend_cooldown_s",
        "discovery_blend_cooldown_s",
        mode="before",
    )
    @classmethod
    def _non_negative_float(cls, value: Any, info: Any) -> float:
        return _require_finite_float(
            value,
            field_name=str(info.field_name),
            minimum=0.0,
        )

    @model_validator(mode="after")
    def _validate_bounds(self) -> GuerrillaConcealmentConfig:
        if self.saturation_population_density_per_km2 <= self.min_population_density_per_km2:
            raise ValueError(
                "saturation_population_density_per_km2 must exceed "
                "min_population_density_per_km2",
            )
        if self.max_concealment_duration_s < self.min_concealment_duration_s:
            raise ValueError(
                "max_concealment_duration_s must be at least min_concealment_duration_s",
            )
        return self

    def config_fingerprint(self) -> str:
        """Return a deterministic SHA-256 digest of this exact configuration."""
        payload = json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class UnconventionalScenarioConfig(BaseModel):
    """Scenario-level configuration for unconventional warfare subsystems."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    concealment: GuerrillaConcealmentConfig = Field(
        default_factory=GuerrillaConcealmentConfig,
    )


# ---------------------------------------------------------------------------
# Authoritative Events (JSON-native scalar payloads for Recorder / API)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuerrillaConcealedEvent(Event):
    """Published when a guerrilla unit successfully blends into a populated area."""

    unit_id: str
    side: str
    position_easting_m: float
    position_northing_m: float
    population_density_per_km2: float
    region_id: str | None
    blend_probability: float
    re_emerge_due_time_s: float
    concealment_cycle: int
    logical_time_s: float


@dataclass(frozen=True)
class GuerrillaBlendFailedEvent(Event):
    """Published when a guerrilla disengage attempt does not enter concealment."""

    unit_id: str
    side: str
    position_easting_m: float
    position_northing_m: float
    population_density_per_km2: float
    blend_probability: float
    reason: str
    logical_time_s: float


@dataclass(frozen=True)
class GuerrillaReEmergedEvent(Event):
    """Published when a concealed guerrilla unit reconstitutes and re-emerges."""

    unit_id: str
    side: str
    position_easting_m: float
    position_northing_m: float
    concealed_duration_s: float
    concealment_cycle: int
    logical_time_s: float


@dataclass(frozen=True)
class GuerrillaDiscoveredEvent(Event):
    """Published when COIN population screening uncovers a concealed guerrilla."""

    unit_id: str
    side: str
    discovering_side: str
    discovering_unit_ids: tuple[str, ...]
    position_easting_m: float
    position_northing_m: float
    screening_force_count: int
    screening_hazard_rate_per_hour: float
    concealed_duration_s: float
    logical_time_s: float


@dataclass(frozen=True)
class GuerrillaDispersedEvent(Event):
    """Published when a guerrilla unit transitions to terminal non-morale dispersal."""

    unit_id: str
    side: str
    position_easting_m: float
    position_northing_m: float
    casualty_fraction: float
    concealment_cycles: int
    reason: str
    logical_time_s: float


# ---------------------------------------------------------------------------
# Typed State Records & Restore Plans
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GuerrillaConcealmentRecord:
    """Immutable per-unit non-morale concealment lifecycle record."""

    unit_id: str
    side: str
    state: ConcealmentState
    entered_time_s: float | None = None
    re_emerge_due_time_s: float | None = None
    blend_position: tuple[float, float, float] | None = None
    blend_population_density_per_km2: float | None = None
    blend_region_id: str | None = None
    concealment_cycles: int = 0
    failed_blend_attempts: int = 0
    last_transition_time_s: float = 0.0
    blend_cooldown_until_s: float = 0.0
    discovery_exposure_until_s: float | None = None
    last_cause: str = "blended_into_population"

    def to_state(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "side": self.side,
            "state": self.state.value,
            "entered_time_s": self.entered_time_s,
            "re_emerge_due_time_s": self.re_emerge_due_time_s,
            "blend_position": (
                list(self.blend_position) if self.blend_position is not None else None
            ),
            "blend_population_density_per_km2": self.blend_population_density_per_km2,
            "blend_region_id": self.blend_region_id,
            "concealment_cycles": self.concealment_cycles,
            "failed_blend_attempts": self.failed_blend_attempts,
            "last_transition_time_s": self.last_transition_time_s,
            "blend_cooldown_until_s": self.blend_cooldown_until_s,
            "discovery_exposure_until_s": self.discovery_exposure_until_s,
            "last_cause": self.last_cause,
        }


@dataclass(frozen=True, slots=True)
class GuerrillaBlendOutcome:
    """Typed outcome of a guerrilla populated-area blend attempt."""

    blended: bool
    state: ConcealmentState
    blend_probability: float
    population_density_per_km2: float
    reason: str
    record: GuerrillaConcealmentRecord | None = None


@dataclass(frozen=True, slots=True)
class ConcealmentRestorePlan:
    """Owner-bound validated restore plan for :class:`GuerrillaConcealmentManager`."""

    owner_id: int
    records: tuple[tuple[str, GuerrillaConcealmentRecord], ...]


_RECORD_STATE_KEYS: frozenset[str] = frozenset(
    {
        "unit_id",
        "side",
        "state",
        "entered_time_s",
        "re_emerge_due_time_s",
        "blend_position",
        "blend_population_density_per_km2",
        "blend_region_id",
        "concealment_cycles",
        "failed_blend_attempts",
        "last_transition_time_s",
        "blend_cooldown_until_s",
        "discovery_exposure_until_s",
        "last_cause",
    }
)


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class GuerrillaConcealmentManager:
    """Single authoritative owner of non-morale guerrilla concealment state.

    RNG Stream Ownership
    --------------------
    - ``combat_rng`` (``ModuleId.COMBAT``): blend success roll and reconstitution
      duration sampling.
    - ``population_rng`` (``ModuleId.POPULATION``): COIN population-screening
      discovery draws.
    """

    def __init__(
        self,
        event_bus: EventBus,
        combat_rng: np.random.Generator,
        *,
        population_rng: np.random.Generator | None = None,
        config: GuerrillaConcealmentConfig | None = None,
    ) -> None:
        if not isinstance(combat_rng, np.random.Generator):
            raise TypeError("GuerrillaConcealmentManager requires a numpy Generator for combat_rng")
        if population_rng is not None and not isinstance(population_rng, np.random.Generator):
            raise TypeError("population_rng must be a numpy Generator or None")
        self._event_bus = event_bus
        self._combat_rng = combat_rng
        self._population_rng = population_rng if population_rng is not None else combat_rng
        self._config = config or GuerrillaConcealmentConfig()
        self._records: dict[str, GuerrillaConcealmentRecord] = {}

    # ------------------------------------------------------------------
    # Read-only queries
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self._config.enabled)

    @property
    def config(self) -> GuerrillaConcealmentConfig:
        return self._config

    def config_fingerprint(self) -> str:
        return self._config.config_fingerprint()

    @property
    def records(self) -> Mapping[str, GuerrillaConcealmentRecord]:
        """Read-only view of concealment records in canonical sorted order."""
        return MappingProxyType(
            {uid: self._records[uid] for uid in sorted(self._records)}
        )

    def has_records(self) -> bool:
        return bool(self._records)

    def record_for(self, unit_id: str) -> GuerrillaConcealmentRecord | None:
        return self._records.get(unit_id)

    def state_of(self, unit_id: str) -> ConcealmentState:
        record = self._records.get(unit_id)
        return record.state if record is not None else ConcealmentState.ACTIVE

    def is_concealed(self, unit_id: str) -> bool:
        return self.state_of(unit_id) is ConcealmentState.CONCEALED

    def is_dispersed(self, unit_id: str) -> bool:
        return self.state_of(unit_id) is ConcealmentState.DISPERSED

    def is_combat_excluded(self, unit_id: str) -> bool:
        """Return True while *unit_id* is hidden (CONCEALED) or terminally DISPERSED."""
        return self.state_of(unit_id) in (
            ConcealmentState.CONCEALED,
            ConcealmentState.DISPERSED,
        )

    def concealed_unit_ids(self) -> frozenset[str]:
        return frozenset(
            uid
            for uid, rec in self._records.items()
            if rec.state is ConcealmentState.CONCEALED
        )

    def dispersed_unit_ids(self) -> frozenset[str]:
        return frozenset(
            uid
            for uid, rec in self._records.items()
            if rec.state is ConcealmentState.DISPERSED
        )

    def excluded_unit_ids(self) -> frozenset[str]:
        return frozenset(
            uid
            for uid, rec in self._records.items()
            if rec.state in (ConcealmentState.CONCEALED, ConcealmentState.DISPERSED)
        )

    def is_post_discovery_exposed(self, unit_id: str, elapsed_s: float) -> bool:
        """Return True while a discovered guerrilla is inside its exposure window."""
        rec = self._records.get(unit_id)
        if rec is None or rec.state is not ConcealmentState.DISCOVERED:
            return False
        return (
            rec.discovery_exposure_until_s is not None
            and elapsed_s < rec.discovery_exposure_until_s
        )

    # ------------------------------------------------------------------
    # Probability & hazard math (pure deterministic queries)
    # ------------------------------------------------------------------

    def _disposition_blend_multiplier(
        self,
        unit_side: str,
        query: PopulationQueryResult,
    ) -> float:
        cfg = self._config
        if query.sympathetic_side is not None:
            if query.sympathetic_side == unit_side:
                return cfg.hostile_disposition_blend_multiplier
            return cfg.friendly_disposition_blend_multiplier
        if query.disposition is Disposition.FRIENDLY:
            return cfg.friendly_disposition_blend_multiplier
        if query.disposition is Disposition.HOSTILE:
            return cfg.hostile_disposition_blend_multiplier
        return cfg.neutral_disposition_blend_multiplier

    def _disposition_screening_multiplier(
        self,
        guerrilla_side: str,
        discovering_side: str,
        query: PopulationQueryResult,
    ) -> float:
        cfg = self._config
        if query.sympathetic_side is not None:
            if query.sympathetic_side == guerrilla_side:
                return cfg.hostile_disposition_screening_multiplier
            if query.sympathetic_side == discovering_side:
                return cfg.friendly_disposition_screening_multiplier
            return cfg.neutral_disposition_screening_multiplier
        if query.disposition is Disposition.FRIENDLY:
            return cfg.friendly_disposition_screening_multiplier
        if query.disposition is Disposition.HOSTILE:
            return cfg.hostile_disposition_screening_multiplier
        return cfg.neutral_disposition_screening_multiplier

    def compute_blend_probability(
        self,
        *,
        unit_side: str,
        population_query: PopulationQueryResult,
        base_blend_probability: float | None = None,
    ) -> float:
        """Compute populated-area blend probability from UN density + disposition."""
        cfg = self._config
        base_p = (
            cfg.base_blend_probability
            if base_blend_probability is None
            else _require_finite_float(
                base_blend_probability,
                field_name="base_blend_probability",
                minimum=0.0,
                maximum=1.0,
            )
        )
        if not population_query.in_bounds or base_p <= 0.0:
            return 0.0
        density = population_query.density_per_km2
        if density < cfg.min_population_density_per_km2:
            return 0.0
        span = cfg.saturation_population_density_per_km2 - cfg.min_population_density_per_km2
        frac = min(1.0, max(0.0, (density - cfg.min_population_density_per_km2) / span))
        density_factor = 0.5 + 0.5 * frac
        disp_mult = self._disposition_blend_multiplier(unit_side, population_query)
        return min(1.0, max(0.0, base_p * density_factor * disp_mult))

    def compute_screening_hazard_per_hour(
        self,
        *,
        guerrilla_side: str,
        discovering_side: str,
        screening_force_count: int,
        population_query: PopulationQueryResult,
    ) -> float:
        """Compute Koopman-Washburn/Quinlivan screening hazard rate (h^-1)."""
        cfg = self._config
        if screening_force_count <= 0 or cfg.screening_base_hazard_per_hour <= 0.0:
            return 0.0
        area_km2 = math.pi * (cfg.screening_radius_m / 1000.0) ** 2
        local_pop = max(1.0, population_query.density_per_km2 * area_km2)
        force_per_1000 = 1000.0 * float(screening_force_count) / local_pop
        effort = force_per_1000 / cfg.screening_force_density_reference_per_1000
        disp_mult = self._disposition_screening_multiplier(
            guerrilla_side,
            discovering_side,
            population_query,
        )
        return max(0.0, cfg.screening_base_hazard_per_hour * effort * disp_mult)

    # ------------------------------------------------------------------
    # Blend attempt (battle engagement disengage hook)
    # ------------------------------------------------------------------

    def attempt_blend(
        self,
        unit: Unit,
        *,
        population_manager: PopulationManager | None,
        elapsed_s: float,
        timestamp: datetime,
        base_blend_probability: float | None = None,
    ) -> GuerrillaBlendOutcome:
        """Evaluate and execute a populated-area guerrilla concealment attempt.

        Preserves ``Unit.status == UnitStatus.ACTIVE`` and never mutates
        :class:`MoraleRuntime`. Consumes ``ModuleId.COMBAT`` RNG draws only when
        ``enabled`` is True, the unit is eligible, and ``P_blend > 0``.
        """
        unit_id = unit.entity_id
        side = _unit_side_str(unit)
        pos = unit.position
        cfg = self._config

        if not cfg.enabled:
            return GuerrillaBlendOutcome(
                blended=False,
                state=self.state_of(unit_id),
                blend_probability=0.0,
                population_density_per_km2=0.0,
                reason="concealment_disabled",
                record=self._records.get(unit_id),
            )

        if unit.status is not UnitStatus.ACTIVE:
            return GuerrillaBlendOutcome(
                blended=False,
                state=self.state_of(unit_id),
                blend_probability=0.0,
                population_density_per_km2=0.0,
                reason="unit_not_active",
                record=self._records.get(unit_id),
            )

        if not is_guerrilla_unit_type(getattr(unit, "unit_type", "")):
            return GuerrillaBlendOutcome(
                blended=False,
                state=self.state_of(unit_id),
                blend_probability=0.0,
                population_density_per_km2=0.0,
                reason="non_guerrilla_unit",
                record=self._records.get(unit_id),
            )

        if not isinstance(population_manager, PopulationManager):
            raise RuntimeError(
                "Enabled guerrilla concealment requires a production-loaded "
                "PopulationManager boundary",
            )

        existing = self._records.get(unit_id)
        if existing is not None and existing.state in (
            ConcealmentState.CONCEALED,
            ConcealmentState.DISPERSED,
        ):
            return GuerrillaBlendOutcome(
                blended=existing.state is ConcealmentState.CONCEALED,
                state=existing.state,
                blend_probability=0.0,
                population_density_per_km2=(
                    existing.blend_population_density_per_km2 or 0.0
                ),
                reason="already_excluded",
                record=existing,
            )

        query = population_manager.query_at(pos)
        cycles = existing.concealment_cycles if existing is not None else 0
        failed_attempts = existing.failed_blend_attempts if existing is not None else 0

        if existing is not None and elapsed_s < existing.blend_cooldown_until_s:
            return GuerrillaBlendOutcome(
                blended=False,
                state=existing.state,
                blend_probability=0.0,
                population_density_per_km2=query.density_per_km2,
                reason="cooldown_active",
                record=existing,
            )

        if cycles >= cfg.max_concealment_cycles:
            return GuerrillaBlendOutcome(
                blended=False,
                state=self.state_of(unit_id),
                blend_probability=0.0,
                population_density_per_km2=query.density_per_km2,
                reason="max_cycles_reached",
                record=existing,
            )

        blend_prob = self.compute_blend_probability(
            unit_side=side,
            population_query=query,
            base_blend_probability=base_blend_probability,
        )
        if blend_prob <= 0.0:
            new_record = GuerrillaConcealmentRecord(
                unit_id=unit_id,
                side=side,
                state=existing.state if existing is not None else ConcealmentState.ACTIVE,
                entered_time_s=None,
                re_emerge_due_time_s=None,
                blend_position=existing.blend_position if existing is not None else None,
                blend_population_density_per_km2=(
                    existing.blend_population_density_per_km2
                    if existing is not None
                    else None
                ),
                blend_region_id=existing.blend_region_id if existing is not None else None,
                concealment_cycles=cycles,
                failed_blend_attempts=failed_attempts + 1,
                last_transition_time_s=float(elapsed_s),
                blend_cooldown_until_s=float(elapsed_s) + cfg.blend_retry_cooldown_s,
                discovery_exposure_until_s=(
                    existing.discovery_exposure_until_s if existing is not None else None
                ),
                last_cause="blend_failed",
            )
            self._records[unit_id] = new_record
            try:
                self._event_bus.publish(
                    GuerrillaBlendFailedEvent(
                        timestamp=timestamp,
                        source=ModuleId.COMBAT,
                        unit_id=unit_id,
                        side=side,
                        position_easting_m=float(pos.easting),
                        position_northing_m=float(pos.northing),
                        population_density_per_km2=query.density_per_km2,
                        blend_probability=0.0,
                        reason="below_density_threshold",
                        logical_time_s=float(elapsed_s),
                    )
                )
            except BaseException:
                if existing is None:
                    self._records.pop(unit_id, None)
                else:
                    self._records[unit_id] = existing
                raise
            return GuerrillaBlendOutcome(
                blended=False,
                state=new_record.state,
                blend_probability=0.0,
                population_density_per_km2=query.density_per_km2,
                reason="below_density_threshold",
                record=new_record,
            )

        prev_combat_rng_state = self._combat_rng.bit_generator.state
        prev_speed = unit.speed
        roll = float(self._combat_rng.random())
        if roll < blend_prob:
            if cfg.max_concealment_duration_s == cfg.min_concealment_duration_s:
                duration_s = cfg.min_concealment_duration_s
            else:
                duration_s = float(
                    self._combat_rng.uniform(
                        cfg.min_concealment_duration_s,
                        cfg.max_concealment_duration_s,
                    )
                )
            re_emerge_due_s = float(elapsed_s) + duration_s
            next_cycle = cycles + 1
            concealed_rec = GuerrillaConcealmentRecord(
                unit_id=unit_id,
                side=side,
                state=ConcealmentState.CONCEALED,
                entered_time_s=float(elapsed_s),
                re_emerge_due_time_s=re_emerge_due_s,
                blend_position=(
                    float(pos.easting),
                    float(pos.northing),
                    float(pos.altitude),
                ),
                blend_population_density_per_km2=query.density_per_km2,
                blend_region_id=query.region_id,
                concealment_cycles=next_cycle,
                failed_blend_attempts=failed_attempts,
                last_transition_time_s=float(elapsed_s),
                blend_cooldown_until_s=re_emerge_due_s,
                discovery_exposure_until_s=None,
                last_cause="blended_into_population",
            )
            self._records[unit_id] = concealed_rec
            object.__setattr__(unit, "speed", 0.0)
            try:
                self._event_bus.publish(
                    GuerrillaConcealedEvent(
                        timestamp=timestamp,
                        source=ModuleId.COMBAT,
                        unit_id=unit_id,
                        side=side,
                        position_easting_m=float(pos.easting),
                        position_northing_m=float(pos.northing),
                        population_density_per_km2=query.density_per_km2,
                        region_id=query.region_id,
                        blend_probability=blend_prob,
                        re_emerge_due_time_s=re_emerge_due_s,
                        concealment_cycle=next_cycle,
                        logical_time_s=float(elapsed_s),
                    )
                )
            except BaseException:
                if existing is None:
                    self._records.pop(unit_id, None)
                else:
                    self._records[unit_id] = existing
                object.__setattr__(unit, "speed", prev_speed)
                self._combat_rng.bit_generator.state = prev_combat_rng_state
                raise
            logger.info(
                "Guerrilla %s concealed in populated area (density=%.1f/km², P=%.3f, due=%.1fs)",
                unit_id,
                query.density_per_km2,
                blend_prob,
                re_emerge_due_s,
            )
            return GuerrillaBlendOutcome(
                blended=True,
                state=ConcealmentState.CONCEALED,
                blend_probability=blend_prob,
                population_density_per_km2=query.density_per_km2,
                reason="blended_into_population",
                record=concealed_rec,
            )

        failed_rec = GuerrillaConcealmentRecord(
            unit_id=unit_id,
            side=side,
            state=existing.state if existing is not None else ConcealmentState.ACTIVE,
            entered_time_s=None,
            re_emerge_due_time_s=None,
            blend_position=existing.blend_position if existing is not None else None,
            blend_population_density_per_km2=(
                existing.blend_population_density_per_km2
                if existing is not None
                else None
            ),
            blend_region_id=existing.blend_region_id if existing is not None else None,
            concealment_cycles=cycles,
            failed_blend_attempts=failed_attempts + 1,
            last_transition_time_s=float(elapsed_s),
            blend_cooldown_until_s=float(elapsed_s) + cfg.blend_retry_cooldown_s,
            discovery_exposure_until_s=(
                existing.discovery_exposure_until_s if existing is not None else None
            ),
            last_cause="blend_failed",
        )
        self._records[unit_id] = failed_rec
        try:
            self._event_bus.publish(
                GuerrillaBlendFailedEvent(
                    timestamp=timestamp,
                    source=ModuleId.COMBAT,
                    unit_id=unit_id,
                    side=side,
                    position_easting_m=float(pos.easting),
                    position_northing_m=float(pos.northing),
                    population_density_per_km2=query.density_per_km2,
                    blend_probability=blend_prob,
                    reason="blend_roll_failed",
                    logical_time_s=float(elapsed_s),
                )
            )
        except BaseException:
            if existing is None:
                self._records.pop(unit_id, None)
            else:
                self._records[unit_id] = existing
            self._combat_rng.bit_generator.state = prev_combat_rng_state
            raise
        return GuerrillaBlendOutcome(
            blended=False,
            state=failed_rec.state,
            blend_probability=blend_prob,
            population_density_per_km2=query.density_per_km2,
            reason="blend_roll_failed",
            record=failed_rec,
        )

    # ------------------------------------------------------------------
    # Logical-time tick (screening discovery, re-emergence, dispersal)
    # ------------------------------------------------------------------

    @staticmethod
    def _unit_casualty_fraction(
        unit: Unit,
        cumulative_casualties: Mapping[str, int] | None = None,
    ) -> float:
        if unit.personnel:
            total = len(unit.personnel)
            effective = PersonnelManager.effective_count(unit.personnel)
            pers_frac = max(0.0, min(1.0, (total - effective) / float(total)))
            cum_frac = 0.0
            if cumulative_casualties is not None:
                cum = max(0, int(cumulative_casualties.get(unit.entity_id, 0)))
                cum_frac = max(0.0, min(1.0, cum / float(total)))
            return max(pers_frac, cum_frac)
        if cumulative_casualties is not None:
            cum = max(0, int(cumulative_casualties.get(unit.entity_id, 0)))
            return max(0.0, min(1.0, cum / float(max(1, 4 + cum))))
        return 0.0

    @staticmethod
    def _unit_effective_personnel(unit: Unit) -> int:
        if unit.personnel:
            return max(1, PersonnelManager.effective_count(unit.personnel))
        return 4

    def update(
        self,
        *,
        dt_seconds: float,
        elapsed_s: float,
        timestamp: datetime,
        units_by_side: Mapping[str, Sequence[Unit]],
        population_manager: PopulationManager | None,
        cumulative_casualties: Mapping[str, int] | None = None,
    ) -> list[GuerrillaConcealmentRecord]:
        """Advance all concealed units once per logical tick in sorted unit order."""
        if not self._config.enabled:
            return []
        if dt_seconds < 0.0 or not math.isfinite(dt_seconds):
            raise ValueError("dt_seconds must be finite and non-negative")
        if not self._records:
            return []

        unit_by_id: dict[str, Unit] = {
            unit.entity_id: unit
            for side in sorted(units_by_side)
            for unit in units_by_side[side]
        }

        cfg = self._config
        dt_hours = float(dt_seconds) / 3600.0
        transitioned: list[GuerrillaConcealmentRecord] = []

        # Deterministic sorted traversal over concealed records.
        concealed_ids = sorted(
            uid
            for uid, rec in self._records.items()
            if rec.state is ConcealmentState.CONCEALED
        )
        if not concealed_ids:
            return []

        if not isinstance(population_manager, PopulationManager):
            raise RuntimeError(
                "Advancing concealed guerrilla units requires a production-loaded "
                "PopulationManager boundary",
            )

        # Snapshot overt active units (excluding concealed/dispersed units) once per tick.
        overt_units_by_side: dict[str, tuple[Unit, ...]] = {}
        excluded_snapshot = self.excluded_unit_ids()
        for side in sorted(units_by_side):
            overt_units_by_side[side] = tuple(
                sorted(
                    (
                        u
                        for u in units_by_side[side]
                        if u.status is UnitStatus.ACTIVE
                        and u.entity_id not in excluded_snapshot
                    ),
                    key=lambda item: item.entity_id,
                )
            )

        for unit_id in concealed_ids:
            rec = self._records[unit_id]
            unit = unit_by_id.get(unit_id)
            if unit is None:
                continue

            # 1. If physically incapacitated / destroyed / surrendered / routed
            # externally while hidden, clear concealment cleanly.
            if unit.status is not UnitStatus.ACTIVE:
                cas_frac = self._unit_casualty_fraction(unit, cumulative_casualties)
                dispersed = GuerrillaConcealmentRecord(
                    unit_id=unit_id,
                    side=rec.side,
                    state=ConcealmentState.DISPERSED,
                    entered_time_s=None,
                    re_emerge_due_time_s=None,
                    blend_position=rec.blend_position,
                    blend_population_density_per_km2=rec.blend_population_density_per_km2,
                    blend_region_id=rec.blend_region_id,
                    concealment_cycles=rec.concealment_cycles,
                    failed_blend_attempts=rec.failed_blend_attempts,
                    last_transition_time_s=float(elapsed_s),
                    blend_cooldown_until_s=float(elapsed_s),
                    discovery_exposure_until_s=None,
                    last_cause="unit_incapacitated",
                )
                self._records[unit_id] = dispersed
                try:
                    self._event_bus.publish(
                        GuerrillaDispersedEvent(
                            timestamp=timestamp,
                            source=ModuleId.COMBAT,
                            unit_id=unit_id,
                            side=rec.side,
                            position_easting_m=float(unit.position.easting),
                            position_northing_m=float(unit.position.northing),
                            casualty_fraction=cas_frac,
                            concealment_cycles=rec.concealment_cycles,
                            reason="unit_incapacitated",
                            logical_time_s=float(elapsed_s),
                        )
                    )
                except BaseException:
                    self._records[unit_id] = rec
                    raise
                transitioned.append(dispersed)
                continue

            # Skip screening / re-emergence on the exact tick concealment began.
            if rec.entered_time_s is not None and elapsed_s <= rec.entered_time_s:
                continue

            pos = unit.position
            query = population_manager.query_at(pos)
            concealed_duration_s = (
                max(0.0, float(elapsed_s) - rec.entered_time_s)
                if rec.entered_time_s is not None
                else 0.0
            )

            # 2. Counter-insurgency population screening discovery check.
            screening_by_side: dict[str, list[tuple[str, int]]] = {}
            nearest_enemy_dist_m = float("inf")
            for other_side, enemies in overt_units_by_side.items():
                if other_side == rec.side:
                    continue
                for enemy in enemies:
                    dist_m = math.hypot(
                        enemy.position.easting - pos.easting,
                        enemy.position.northing - pos.northing,
                    )
                    if dist_m < nearest_enemy_dist_m:
                        nearest_enemy_dist_m = dist_m
                    if (
                        dist_m <= cfg.screening_radius_m
                        and enemy.domain in (Domain.GROUND, Domain.AMPHIBIOUS)
                    ):
                        screening_by_side.setdefault(other_side, []).append(
                            (enemy.entity_id, self._unit_effective_personnel(enemy))
                        )

            discovered = False
            if dt_hours > 0.0 and screening_by_side:
                # Deterministic side order; pick the side with highest screening force
                # (ties broken by canonical side name) for single screening hazard roll.
                ranked_sides = sorted(
                    screening_by_side.items(),
                    key=lambda item: (-sum(n for _, n in item[1]), item[0]),
                )
                discovering_side, screeners = ranked_sides[0]
                total_screeners = sum(n for _, n in screeners)
                hazard_per_hour = self.compute_screening_hazard_per_hour(
                    guerrilla_side=rec.side,
                    discovering_side=discovering_side,
                    screening_force_count=total_screeners,
                    population_query=query,
                )
                if hazard_per_hour > 0.0:
                    p_disc = -math.expm1(-hazard_per_hour * dt_hours)
                    prev_pop_rng_state = self._population_rng.bit_generator.state
                    if float(self._population_rng.random()) < p_disc:
                        discovered_rec = GuerrillaConcealmentRecord(
                            unit_id=unit_id,
                            side=rec.side,
                            state=ConcealmentState.DISCOVERED,
                            entered_time_s=None,
                            re_emerge_due_time_s=None,
                            blend_position=rec.blend_position,
                            blend_population_density_per_km2=rec.blend_population_density_per_km2,
                            blend_region_id=rec.blend_region_id,
                            concealment_cycles=rec.concealment_cycles,
                            failed_blend_attempts=rec.failed_blend_attempts,
                            last_transition_time_s=float(elapsed_s),
                            blend_cooldown_until_s=(
                                float(elapsed_s) + cfg.discovery_blend_cooldown_s
                            ),
                            discovery_exposure_until_s=(
                                float(elapsed_s) + cfg.discovery_exposure_duration_s
                            ),
                            last_cause="coin_screening_discovery",
                        )
                        self._records[unit_id] = discovered_rec
                        discovering_ids = tuple(sorted(eid for eid, _ in screeners))
                        try:
                            self._event_bus.publish(
                                GuerrillaDiscoveredEvent(
                                    timestamp=timestamp,
                                    source=ModuleId.COMBAT,
                                    unit_id=unit_id,
                                    side=rec.side,
                                    discovering_side=discovering_side,
                                    discovering_unit_ids=discovering_ids,
                                    position_easting_m=float(pos.easting),
                                    position_northing_m=float(pos.northing),
                                    screening_force_count=total_screeners,
                                    screening_hazard_rate_per_hour=hazard_per_hour,
                                    concealed_duration_s=concealed_duration_s,
                                    logical_time_s=float(elapsed_s),
                                )
                            )
                        except BaseException:
                            self._records[unit_id] = rec
                            self._population_rng.bit_generator.state = prev_pop_rng_state
                            raise
                        logger.info(
                            "Guerrilla %s discovered by %s COIN screening (N=%d, lambda=%.3f/h)",
                            unit_id,
                            discovering_side,
                            total_screeners,
                            hazard_per_hour,
                        )
                        transitioned.append(discovered_rec)
                        discovered = True

            if discovered:
                continue

            # 3. Reconstitution completion -> re-emergence or terminal dispersal.
            if rec.re_emerge_due_time_s is not None and elapsed_s >= rec.re_emerge_due_time_s:
                cas_frac = self._unit_casualty_fraction(unit, cumulative_casualties)
                if cas_frac >= cfg.dispersal_casualty_threshold:
                    dispersed = GuerrillaConcealmentRecord(
                        unit_id=unit_id,
                        side=rec.side,
                        state=ConcealmentState.DISPERSED,
                        entered_time_s=None,
                        re_emerge_due_time_s=None,
                        blend_position=rec.blend_position,
                        blend_population_density_per_km2=rec.blend_population_density_per_km2,
                        blend_region_id=rec.blend_region_id,
                        concealment_cycles=rec.concealment_cycles,
                        failed_blend_attempts=rec.failed_blend_attempts,
                        last_transition_time_s=float(elapsed_s),
                        blend_cooldown_until_s=float(elapsed_s),
                        discovery_exposure_until_s=None,
                        last_cause="catastrophic_dispersal",
                    )
                    prev_speed = unit.speed
                    self._records[unit_id] = dispersed
                    object.__setattr__(unit, "speed", 0.0)
                    try:
                        self._event_bus.publish(
                            GuerrillaDispersedEvent(
                                timestamp=timestamp,
                                source=ModuleId.COMBAT,
                                unit_id=unit_id,
                                side=rec.side,
                                position_easting_m=float(pos.easting),
                                position_northing_m=float(pos.northing),
                                casualty_fraction=cas_frac,
                                concealment_cycles=rec.concealment_cycles,
                                reason="catastrophic_dispersal",
                                logical_time_s=float(elapsed_s),
                            )
                        )
                    except BaseException:
                        self._records[unit_id] = rec
                        object.__setattr__(unit, "speed", prev_speed)
                        raise
                    logger.info(
                        "Guerrilla %s terminally dispersed (cas=%.2f >= %.2f)",
                        unit_id,
                        cas_frac,
                        cfg.dispersal_casualty_threshold,
                    )
                    transitioned.append(dispersed)
                elif (
                    nearest_enemy_dist_m >= cfg.re_emergence_safe_enemy_distance_m
                    or concealed_duration_s >= cfg.max_concealment_duration_s
                ):
                    re_emerged = GuerrillaConcealmentRecord(
                        unit_id=unit_id,
                        side=rec.side,
                        state=ConcealmentState.RE_EMERGED,
                        entered_time_s=None,
                        re_emerge_due_time_s=None,
                        blend_position=rec.blend_position,
                        blend_population_density_per_km2=rec.blend_population_density_per_km2,
                        blend_region_id=rec.blend_region_id,
                        concealment_cycles=rec.concealment_cycles,
                        failed_blend_attempts=rec.failed_blend_attempts,
                        last_transition_time_s=float(elapsed_s),
                        blend_cooldown_until_s=(
                            float(elapsed_s) + cfg.re_emergence_blend_cooldown_s
                        ),
                        discovery_exposure_until_s=None,
                        last_cause="reconstituted_re_emergence",
                    )
                    self._records[unit_id] = re_emerged
                    try:
                        self._event_bus.publish(
                            GuerrillaReEmergedEvent(
                                timestamp=timestamp,
                                source=ModuleId.COMBAT,
                                unit_id=unit_id,
                                side=rec.side,
                                position_easting_m=float(pos.easting),
                                position_northing_m=float(pos.northing),
                                concealed_duration_s=concealed_duration_s,
                                concealment_cycle=rec.concealment_cycles,
                                logical_time_s=float(elapsed_s),
                            )
                        )
                    except BaseException:
                        self._records[unit_id] = rec
                        raise
                    logger.info(
                        "Guerrilla %s re-emerged after %.1fs concealed (cycle=%d)",
                        unit_id,
                        concealed_duration_s,
                        rec.concealment_cycles,
                    )
                    transitioned.append(re_emerged)

        return transitioned

    # ------------------------------------------------------------------
    # State persistence (TYPED_ATOMIC)
    # ------------------------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        return {
            "enabled": self._config.enabled,
            "config_fingerprint": self._config.config_fingerprint(),
            "records": {
                uid: self._records[uid].to_state()
                for uid in sorted(self._records)
            },
        }

    def stage_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_state_names: Mapping[str, str] | None = None,
        expected_elapsed_s: float | None = None,
        population_manager: PopulationManager | None = None,
    ) -> ConcealmentRestorePlan:
        """Strictly validate concealment checkpoint state before any live mutation."""
        if not isinstance(state, Mapping) or set(state) != {
            "enabled",
            "config_fingerprint",
            "records",
        }:
            raise ValueError(
                "Concealment checkpoint state must contain exact keys "
                "{'enabled', 'config_fingerprint', 'records'}",
            )
        raw_enabled = state["enabled"]
        if type(raw_enabled) is not bool:
            raise ValueError("Concealment checkpoint enabled must be a strict boolean")
        if raw_enabled != self._config.enabled:
            raise ValueError(
                f"Concealment checkpoint enabled={raw_enabled!r} disagrees with "
                f"runtime enabled={self._config.enabled!r}",
            )
        raw_fp = state["config_fingerprint"]
        if type(raw_fp) is not str or raw_fp != self._config.config_fingerprint():
            raise ValueError(
                "Concealment checkpoint config_fingerprint does not match runtime",
            )
        raw_records = state["records"]
        if not isinstance(raw_records, Mapping):
            raise ValueError("Concealment checkpoint records must be a mapping")
        if not raw_enabled and raw_records:
            raise ValueError(
                "Disabled concealment runtime cannot restore non-empty concealment records",
            )
        if raw_enabled and population_manager is not None and not isinstance(
            population_manager, PopulationManager
        ):
            raise ValueError(
                "Enabled concealment checkpoint requires an exact PopulationManager owner",
            )

        cfg = self._config
        staged: list[tuple[str, GuerrillaConcealmentRecord]] = []
        for map_key, raw_rec in sorted(raw_records.items()):
            unit_id = _require_trimmed_str(map_key, field_name="concealment record key")
            if not isinstance(raw_rec, Mapping) or set(raw_rec) != _RECORD_STATE_KEYS:
                raise ValueError(
                    f"Concealment record {unit_id!r} has invalid key topology",
                )
            if raw_rec["unit_id"] != unit_id:
                raise ValueError(
                    f"Concealment record map key {unit_id!r} disagrees with "
                    f"record.unit_id {raw_rec['unit_id']!r}",
                )
            side = _require_trimmed_str(
                raw_rec["side"],
                field_name=f"concealment[{unit_id!r}].side",
            )
            raw_state_str = raw_rec["state"]
            if type(raw_state_str) is not str:
                raise ValueError(
                    f"concealment[{unit_id!r}].state must be a string",
                )
            try:
                parsed_state = ConcealmentState(raw_state_str)
            except ValueError as exc:
                raise ValueError(
                    f"concealment[{unit_id!r}].state unknown value {raw_state_str!r}",
                ) from exc

            entered_s = (
                None
                if raw_rec["entered_time_s"] is None
                else _require_finite_float(
                    raw_rec["entered_time_s"],
                    field_name=f"concealment[{unit_id!r}].entered_time_s",
                    minimum=0.0,
                )
            )
            re_emerge_s = (
                None
                if raw_rec["re_emerge_due_time_s"] is None
                else _require_finite_float(
                    raw_rec["re_emerge_due_time_s"],
                    field_name=f"concealment[{unit_id!r}].re_emerge_due_time_s",
                    minimum=0.0,
                )
            )
            raw_pos = raw_rec["blend_position"]
            blend_pos: tuple[float, float, float] | None
            if raw_pos is None:
                blend_pos = None
            else:
                if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
                    raise ValueError(
                        f"concealment[{unit_id!r}].blend_position must be a 3-element ENU sequence",
                    )
                blend_pos = (
                    _require_finite_float(
                        raw_pos[0],
                        field_name=f"concealment[{unit_id!r}].blend_position[0]",
                    ),
                    _require_finite_float(
                        raw_pos[1],
                        field_name=f"concealment[{unit_id!r}].blend_position[1]",
                    ),
                    _require_finite_float(
                        raw_pos[2],
                        field_name=f"concealment[{unit_id!r}].blend_position[2]",
                    ),
                )
            blend_density = (
                None
                if raw_rec["blend_population_density_per_km2"] is None
                else _require_finite_float(
                    raw_rec["blend_population_density_per_km2"],
                    field_name=f"concealment[{unit_id!r}].blend_population_density_per_km2",
                    minimum=0.0,
                )
            )
            blend_region = (
                None
                if raw_rec["blend_region_id"] is None
                else _require_trimmed_str(
                    raw_rec["blend_region_id"],
                    field_name=f"concealment[{unit_id!r}].blend_region_id",
                )
            )
            cycles = raw_rec["concealment_cycles"]
            if type(cycles) is not int or cycles < 0 or cycles > cfg.max_concealment_cycles:
                raise ValueError(
                    f"concealment[{unit_id!r}].concealment_cycles must be an integer "
                    f"in [0, {cfg.max_concealment_cycles}]",
                )
            failed_attempts = raw_rec["failed_blend_attempts"]
            if type(failed_attempts) is not int or failed_attempts < 0:
                raise ValueError(
                    f"concealment[{unit_id!r}].failed_blend_attempts must be a non-negative integer",
                )
            last_trans_s = _require_finite_float(
                raw_rec["last_transition_time_s"],
                field_name=f"concealment[{unit_id!r}].last_transition_time_s",
                minimum=0.0,
            )
            cooldown_s = _require_finite_float(
                raw_rec["blend_cooldown_until_s"],
                field_name=f"concealment[{unit_id!r}].blend_cooldown_until_s",
                minimum=0.0,
            )
            disc_exp_s = (
                None
                if raw_rec["discovery_exposure_until_s"] is None
                else _require_finite_float(
                    raw_rec["discovery_exposure_until_s"],
                    field_name=f"concealment[{unit_id!r}].discovery_exposure_until_s",
                    minimum=0.0,
                )
            )
            last_cause = raw_rec["last_cause"]
            if type(last_cause) is not str or last_cause not in _ALLOWED_CONCEALMENT_CAUSES:
                raise ValueError(
                    f"concealment[{unit_id!r}].last_cause {last_cause!r} is invalid",
                )

            if expected_elapsed_s is not None and last_trans_s > expected_elapsed_s:
                raise ValueError(
                    f"concealment[{unit_id!r}].last_transition_time_s ({last_trans_s}) "
                    f"exceeds checkpoint elapsed_s ({expected_elapsed_s})",
                )

            # State-specific structural, chronological, and population-boundary invariants
            if parsed_state is ConcealmentState.CONCEALED:
                if (
                    entered_s is None
                    or re_emerge_s is None
                    or blend_pos is None
                    or blend_density is None
                ):
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} requires entered_time_s, "
                        "re_emerge_due_time_s, blend_position, and blend_population_density_per_km2",
                    )
                if disc_exp_s is not None:
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} cannot retain discovery_exposure_until_s",
                    )
                if last_cause != "blended_into_population":
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} must have last_cause='blended_into_population'",
                    )
                if (
                    not math.isclose(entered_s, last_trans_s, rel_tol=1e-9, abs_tol=1e-6)
                    or re_emerge_s < entered_s
                ):
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} violates concealment chronology",
                    )
                if not math.isclose(cooldown_s, re_emerge_s, rel_tol=1e-9, abs_tol=1e-6):
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} blend_cooldown_until_s ({cooldown_s}) "
                        f"must match re_emerge_due_time_s ({re_emerge_s})",
                    )
                planned_duration = re_emerge_s - entered_s
                if (
                    planned_duration < cfg.min_concealment_duration_s - 1e-6
                    or planned_duration > cfg.max_concealment_duration_s + 1e-6
                ):
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} planned duration {planned_duration:.3f}s "
                        f"is outside [{cfg.min_concealment_duration_s}, {cfg.max_concealment_duration_s}]",
                    )
                if expected_elapsed_s is not None and entered_s > expected_elapsed_s:
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} entered_time_s exceeds elapsed_s",
                    )
                if blend_density < cfg.min_population_density_per_km2:
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} population density "
                        f"{blend_density} is below min_population_density_per_km2 "
                        f"({cfg.min_population_density_per_km2})",
                    )
                if cycles < 1:
                    raise ValueError(
                        f"CONCEALED record {unit_id!r} requires concealment_cycles >= 1",
                    )
                if population_manager is not None:
                    blend_pt = Position(blend_pos[0], blend_pos[1], blend_pos[2])
                    if not population_manager.contains(blend_pt):
                        raise ValueError(
                            f"CONCEALED record {unit_id!r} blend_position lies outside "
                            "the production PopulationManager bounds",
                        )
                    pop_query = population_manager.query_at(blend_pt)
                    if pop_query.density_per_km2 < cfg.min_population_density_per_km2:
                        raise ValueError(
                            f"CONCEALED record {unit_id!r} blend_position density "
                            f"({pop_query.density_per_km2}) is below min_population_density_per_km2",
                        )
                    if not math.isclose(
                        blend_density,
                        pop_query.density_per_km2,
                        rel_tol=1e-9,
                        abs_tol=1e-6,
                    ):
                        raise ValueError(
                            f"CONCEALED record {unit_id!r} blend_population_density_per_km2 "
                            f"({blend_density}) disagrees with PopulationManager ({pop_query.density_per_km2})",
                        )
                    if blend_region != pop_query.region_id:
                        raise ValueError(
                            f"CONCEALED record {unit_id!r} blend_region_id {blend_region!r} "
                            f"disagrees with PopulationManager region {pop_query.region_id!r}",
                        )
            else:
                if entered_s is not None or re_emerge_s is not None:
                    raise ValueError(
                        f"Non-concealed record {unit_id!r} ({parsed_state.value}) "
                        "cannot retain active entered_time_s or re_emerge_due_time_s",
                    )
                if parsed_state is ConcealmentState.ACTIVE:
                    if disc_exp_s is not None:
                        raise ValueError(
                            f"ACTIVE record {unit_id!r} cannot retain discovery_exposure_until_s",
                        )
                    if last_cause != "blend_failed" or failed_attempts < 1:
                        raise ValueError(
                            f"ACTIVE record {unit_id!r} requires last_cause='blend_failed' and failed_blend_attempts >= 1",
                        )
                elif parsed_state is ConcealmentState.RE_EMERGED:
                    if cycles < 1:
                        raise ValueError(
                            f"RE_EMERGED record {unit_id!r} requires concealment_cycles >= 1",
                        )
                    if disc_exp_s is not None:
                        raise ValueError(
                            f"RE_EMERGED record {unit_id!r} cannot retain discovery_exposure_until_s",
                        )
                    if last_cause not in {"reconstituted_re_emergence", "blend_failed"}:
                        raise ValueError(
                            f"RE_EMERGED record {unit_id!r} has invalid last_cause {last_cause!r}",
                        )
                    if last_cause == "blend_failed" and failed_attempts < 1:
                        raise ValueError(
                            f"RE_EMERGED record {unit_id!r} with last_cause='blend_failed' requires failed_blend_attempts >= 1",
                        )
                elif parsed_state is ConcealmentState.DISCOVERED:
                    if cycles < 1:
                        raise ValueError(
                            f"DISCOVERED record {unit_id!r} requires concealment_cycles >= 1",
                        )
                    if disc_exp_s is None:
                        raise ValueError(
                            f"DISCOVERED record {unit_id!r} requires discovery_exposure_until_s",
                        )
                    if last_cause == "coin_screening_discovery":
                        if not math.isclose(
                            disc_exp_s - last_trans_s,
                            cfg.discovery_exposure_duration_s,
                            rel_tol=1e-9,
                            abs_tol=1e-6,
                        ):
                            raise ValueError(
                                f"DISCOVERED record {unit_id!r} discovery_exposure_until_s "
                                "disagrees with discovery_exposure_duration_s",
                            )
                    elif last_cause == "blend_failed":
                        if failed_attempts < 1 or disc_exp_s > last_trans_s + cfg.discovery_exposure_duration_s + 1e-6:
                            raise ValueError(
                                f"DISCOVERED record {unit_id!r} with last_cause='blend_failed' has inconsistent exposure or attempts",
                            )
                    else:
                        raise ValueError(
                            f"DISCOVERED record {unit_id!r} has invalid last_cause {last_cause!r}",
                        )
                elif parsed_state is ConcealmentState.DISPERSED:
                    if cycles < 1:
                        raise ValueError(
                            f"DISPERSED record {unit_id!r} requires concealment_cycles >= 1",
                        )
                    if disc_exp_s is not None:
                        raise ValueError(
                            f"DISPERSED record {unit_id!r} cannot retain discovery_exposure_until_s",
                        )
                    if last_cause not in {"catastrophic_dispersal", "unit_incapacitated"}:
                        raise ValueError(
                            f"DISPERSED record {unit_id!r} has invalid last_cause {last_cause!r}",
                        )
                if population_manager is not None:
                    if blend_pos is not None and not population_manager.contains(
                        Position(blend_pos[0], blend_pos[1], blend_pos[2])
                    ):
                        raise ValueError(
                            f"Record {unit_id!r} blend_position lies outside PopulationManager bounds",
                        )
                    if blend_region is not None and blend_region not in population_manager._regions:
                        raise ValueError(
                            f"Record {unit_id!r} blend_region_id {blend_region!r} is unknown to PopulationManager",
                        )

            # Cross-owner split-brain validation against live roster & MoraleRuntime
            if expected_units is not None:
                live_unit = expected_units.get(unit_id)
                if live_unit is None:
                    raise ValueError(
                        f"Concealment record references unknown unit {unit_id!r}",
                    )
                if not is_guerrilla_unit_type(getattr(live_unit, "unit_type", "")):
                    raise ValueError(
                        f"Concealment record {unit_id!r} references non-guerrilla "
                        f"unit_type {getattr(live_unit, 'unit_type', '')!r}",
                    )
                live_side = _unit_side_str(live_unit)
                if live_side != side:
                    raise ValueError(
                        f"Concealment record {unit_id!r} side {side!r} disagrees "
                        f"with live unit side {live_side!r}",
                    )
                if parsed_state is ConcealmentState.CONCEALED:
                    if live_unit.status is not UnitStatus.ACTIVE:
                        raise ValueError(
                            f"CONCEALED unit {unit_id!r} must retain UnitStatus.ACTIVE "
                            f"(found {live_unit.status.name}); concealment cannot "
                            "coexist with ROUTING, DESTROYED, DISABLED, or SURRENDERED",
                        )
                    assert blend_pos is not None
                    live_pos = live_unit.position
                    if not (
                        math.isclose(blend_pos[0], live_pos.easting, rel_tol=1e-9, abs_tol=1e-6)
                        and math.isclose(blend_pos[1], live_pos.northing, rel_tol=1e-9, abs_tol=1e-6)
                        and math.isclose(blend_pos[2], live_pos.altitude, rel_tol=1e-9, abs_tol=1e-6)
                    ):
                        raise ValueError(
                            f"CONCEALED unit {unit_id!r} blend_position {blend_pos!r} "
                            f"disagrees with live unit position ({live_pos.easting}, "
                            f"{live_pos.northing}, {live_pos.altitude})",
                        )
                elif parsed_state is ConcealmentState.DISPERSED:
                    if last_cause == "unit_incapacitated":
                        if live_unit.status is UnitStatus.ACTIVE:
                            raise ValueError(
                                f"DISPERSED unit {unit_id!r} with last_cause='unit_incapacitated' "
                                "cannot have UnitStatus.ACTIVE",
                            )
                    elif live_unit.status is not UnitStatus.ACTIVE:
                        raise ValueError(
                            f"DISPERSED unit {unit_id!r} with last_cause={last_cause!r} "
                            f"must retain UnitStatus.ACTIVE (found {live_unit.status.name})",
                        )

            if expected_morale_state_names is not None and unit_id in expected_morale_state_names:
                morale_name = expected_morale_state_names[unit_id]
                if parsed_state is ConcealmentState.CONCEALED and morale_name in {
                    "ROUTED",
                    "SURRENDERED",
                }:
                    raise ValueError(
                        f"CONCEALED unit {unit_id!r} conflicts with MoraleRuntime "
                        f"state {morale_name!r} (REM-032 non-morale invariant)",
                    )
                if (
                    parsed_state is ConcealmentState.DISPERSED
                    and last_cause != "unit_incapacitated"
                    and morale_name in {"ROUTED", "SURRENDERED"}
                ):
                    raise ValueError(
                        f"DISPERSED unit {unit_id!r} conflicts with MoraleRuntime "
                        f"state {morale_name!r} (REM-032 non-morale invariant)",
                    )

            staged.append(
                (
                    unit_id,
                    GuerrillaConcealmentRecord(
                        unit_id=unit_id,
                        side=side,
                        state=parsed_state,
                        entered_time_s=entered_s,
                        re_emerge_due_time_s=re_emerge_s,
                        blend_position=blend_pos,
                        blend_population_density_per_km2=blend_density,
                        blend_region_id=blend_region,
                        concealment_cycles=cycles,
                        failed_blend_attempts=failed_attempts,
                        last_transition_time_s=last_trans_s,
                        blend_cooldown_until_s=cooldown_s,
                        discovery_exposure_until_s=disc_exp_s,
                        last_cause=last_cause,
                    ),
                )
            )

        return ConcealmentRestorePlan(owner_id=id(self), records=tuple(staged))

    def commit_state(self, plan: ConcealmentRestorePlan) -> None:
        if not isinstance(plan, ConcealmentRestorePlan) or plan.owner_id != id(self):
            raise ValueError("ConcealmentRestorePlan belongs to another runtime")
        self._records = {uid: rec for uid, rec in plan.records}

    def set_state(
        self,
        state: Mapping[str, Any],
        *,
        expected_units: Mapping[str, Unit] | None = None,
        expected_morale_state_names: Mapping[str, str] | None = None,
        expected_elapsed_s: float | None = None,
        population_manager: PopulationManager | None = None,
    ) -> None:
        self.commit_state(
            self.stage_state(
                state,
                expected_units=expected_units,
                expected_morale_state_names=expected_morale_state_names,
                expected_elapsed_s=expected_elapsed_s,
                population_manager=population_manager,
            )
        )
