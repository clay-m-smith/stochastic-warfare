"""Escalation ladder state machine (0--10 scale).

Phase 24a-1.  Models the desperation-driven escalation process from
conventional operations through ROE relaxation, prohibited methods,
chemical/biological, and nuclear employment.  Transition thresholds
are modulated by commander personality (violation tolerance and
escalation awareness).

Desperation index is a weighted composite of five factors:
casualty ratio, supply deprivation, morale collapse, stalemate
duration, and domestic political pressure.
"""

from __future__ import annotations

import enum
import math
from datetime import datetime
from itertools import pairwise

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId

from stochastic_warfare.escalation.events import EscalationLevelChangeEvent

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class EscalationLevel(enum.IntEnum):
    """Ten-rung escalation ladder from conventional to general nuclear."""

    CONVENTIONAL = 0
    ROE_RELAXATION = 1
    COLLATERAL_ACCEPTANCE = 2
    ROE_VIOLATIONS = 3
    PROHIBITED_METHODS = 4
    CHEMICAL = 5
    BIOLOGICAL = 6
    TACTICAL_NUCLEAR = 7
    THEATER_NUCLEAR = 8
    STRATEGIC_NUCLEAR_LIMITED = 9
    STRATEGIC_NUCLEAR_GENERAL = 10


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class DesperationWeights(BaseModel):
    """Weights for the five desperation factors (must sum to ~1.0).

    Source: Kahn, "On Escalation" (1965), Ch. 2 — casualties and supply
    deprivation are the primary drivers; political pressure and stalemate
    are secondary but accumulate over time.  Schelling, "Arms and
    Influence" (1966), Ch. 3 — stalemate duration as escalation catalyst.
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always",
    )

    casualty: float = Field(default=0.30, ge=0, le=1)
    supply: float = Field(default=0.20, ge=0, le=1)
    morale: float = Field(default=0.20, ge=0, le=1)
    stalemate: float = Field(default=0.15, ge=0, le=1)
    political: float = Field(default=0.15, ge=0, le=1)
    stalemate_normalize_s: float = Field(default=259200.0, gt=0)  # 72 hours

    @model_validator(mode="after")
    def _normalized(self) -> DesperationWeights:
        total = self.casualty + self.supply + self.morale + self.stalemate + self.political
        if not math.isclose(total, 1.0):
            raise ValueError("desperation weights must sum to 1")
        return self


class EscalationLadderConfig(BaseModel):
    """Configuration for the escalation ladder.

    Source: Kahn, "On Escalation" (1965) — 44-rung ladder compressed to
    11 levels.  Entry thresholds spaced to model increasing reluctance at
    higher levels.  Hysteresis 0.7 prevents oscillation (Schelling:
    commitment mechanisms make de-escalation harder than escalation).
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always",
    )

    entry_thresholds: list[float] = Field(
        default_factory=lambda: [
            0.0, 0.15, 0.25, 0.35, 0.50,
            0.60, 0.70, 0.80, 0.85, 0.90, 0.95,
        ],
    )
    """Desperation threshold to enter each escalation level."""

    hysteresis_factor: float = Field(default=0.7, ge=0, le=1)
    """Exit threshold = entry threshold * hysteresis_factor."""

    desperation_weights: DesperationWeights = Field(
        default_factory=DesperationWeights,
    )
    """Weights for desperation index computation."""

    cooldown_s: float = Field(default=3600.0, ge=0)
    """Minimum seconds between escalation transitions."""

    @field_validator("entry_thresholds")
    @classmethod
    def _ordered_thresholds(cls, values: list[float]) -> list[float]:
        if len(values) != len(EscalationLevel) or values[0] != 0:
            raise ValueError("expected one threshold per level, starting at zero")
        # The shipped conventional_only.yaml uses repeated values above 1.
        if any(a > b for a, b in pairwise(values)):
            raise ValueError("entry thresholds must be nondecreasing")
        return values


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class EscalationLadder:
    """Escalation state machine tracking per-side escalation level.

    Parameters
    ----------
    event_bus : EventBus
        Publishes ``EscalationLevelChangeEvent`` on transitions.
    rng : np.random.Generator
        PRNG stream (reserved for future stochastic extensions).
    config : EscalationLadderConfig | None
        Configuration.  Defaults to standard thresholds.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: EscalationLadderConfig | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._rng = rng
        self._config = config or EscalationLadderConfig()
        self._levels: dict[str, EscalationLevel] = {}
        self._last_transition_time: dict[str, datetime | None] = {}
        self._stalemate_duration_s: dict[str, float] = {}
        self._last_objective_counts: dict[str, int] = {}
        self._last_enemy_casualties: dict[str, int] = {}
        self._last_desperation: dict[str, float] = {}

    @property
    def config(self) -> EscalationLadderConfig:
        """Validated escalation ladder configuration."""
        return self._config

    @property
    def current_level(self) -> int:
        """Highest active escalation level across all tracked sides."""
        return max(
            (lv.value for lv in self._levels.values()),
            default=EscalationLevel.CONVENTIONAL.value,
        )

    # -- Public API ---------------------------------------------------------

    def compute_desperation(
        self,
        side: str,
        casualties_sustained: float,
        initial_strength: float,
        supply_state: float,
        avg_morale: float,
        stalemate_duration_s: float,
        domestic_pressure: float,
    ) -> float:
        """Compute composite desperation index in [0, 1].

        Parameters
        ----------
        side : str
            Side identifier (unused in calculation, included for logging).
        casualties_sustained : float
            Total casualties suffered.
        initial_strength : float
            Starting force strength.
        supply_state : float
            Current supply state in [0, 1] (1.0 = fully supplied).
        avg_morale : float
            Average morale in [0, 1] (1.0 = perfect morale).
        stalemate_duration_s : float
            Duration of stalemate in seconds.
        domestic_pressure : float
            Domestic political pressure in [0, 1].

        Returns
        -------
        float
            Composite desperation index clamped to [0, 1].
        """
        w = self._config.desperation_weights

        casualty_factor = min(1.0, max(0.0,
            casualties_sustained / max(initial_strength, 1)
        ))
        supply_factor = min(1.0, max(0.0, 1.0 - supply_state))
        morale_factor = min(1.0, max(0.0, 1.0 - avg_morale))
        stalemate_factor = min(1.0, max(0.0,
            stalemate_duration_s / w.stalemate_normalize_s
        ))
        political_factor = min(1.0, max(0.0, domestic_pressure))

        desperation = (
            w.casualty * casualty_factor
            + w.supply * supply_factor
            + w.morale * morale_factor
            + w.stalemate * stalemate_factor
            + w.political * political_factor
        )
        result = min(1.0, max(0.0, desperation))
        self._last_desperation[side] = result

        logger.debug(
            "Desperation[%s]: cas=%.3f sup=%.3f mor=%.3f stl=%.3f pol=%.3f => %.3f",
            side, casualty_factor, supply_factor, morale_factor,
            stalemate_factor, political_factor, result,
        )
        return result

    def advance_stalemate(
        self,
        side: str,
        dt_s: float,
        *,
        objectives_held: int,
        total_objectives: int,
        enemy_casualties: int,
    ) -> float:
        """Advance or reset deterministic stalemate duration for *side*.

        Stalemate resets to zero when *side* holds all objectives, gains an
        objective compared with its previous evaluation, or inflicts fresh
        casualties on opposing sides.  Otherwise it accumulates by *dt_s*.
        """
        if isinstance(dt_s, bool) or not isinstance(dt_s, (int, float)) or not math.isfinite(float(dt_s)) or dt_s < 0:
            raise ValueError("dt_s must be a finite non-negative number")
        prev_obj = self._last_objective_counts.get(side)
        prev_enemy_cas = self._last_enemy_casualties.get(side)

        if total_objectives > 0 and objectives_held >= total_objectives:
            stalemate = 0.0
        elif prev_obj is not None and objectives_held > prev_obj:
            stalemate = 0.0
        elif prev_enemy_cas is not None and enemy_casualties > prev_enemy_cas:
            stalemate = 0.0
        else:
            stalemate = self._stalemate_duration_s.get(side, 0.0) + float(dt_s)

        self._last_objective_counts[side] = int(objectives_held)
        self._last_enemy_casualties[side] = int(enemy_casualties)
        self._stalemate_duration_s[side] = stalemate
        return stalemate

    def get_stalemate_duration(self, side: str) -> float:
        """Return accumulated stalemate duration in seconds for *side*."""
        return self._stalemate_duration_s.get(side, 0.0)

    def get_last_desperation(self, side: str) -> float:
        """Return last computed desperation index for *side* (default 0.0)."""
        return self._last_desperation.get(side, 0.0)

    def evaluate_transition(
        self,
        side: str,
        desperation: float,
        commander_violation_tolerance: float,
        commander_escalation_awareness: float,
        timestamp: datetime,
    ) -> EscalationLevel | None:
        """Evaluate whether the escalation level should change.

        Parameters
        ----------
        side : str
            Side identifier.
        desperation : float
            Current desperation index [0, 1].
        commander_violation_tolerance : float
            Commander's willingness to violate norms [0, 1].
            Higher values lower entry thresholds.
        commander_escalation_awareness : float
            Commander's awareness of escalation consequences [0, 1].
            Higher values inhibit escalation.
        timestamp : datetime
            Current simulation time.

        Returns
        -------
        EscalationLevel | None
            New level if transition occurred, None otherwise.
        """
        current = self.get_level(side)
        last_time = self._last_transition_time.get(side)

        # Enforce cooldown
        if last_time is not None:
            elapsed = (timestamp - last_time).total_seconds()
            if elapsed < self._config.cooldown_s:
                return None

        # --- Check escalation (scan from highest down) ---
        for level_val in range(len(EscalationLevel) - 1, current.value, -1):
            level = EscalationLevel(level_val)
            entry_threshold = (
                self._config.entry_thresholds[level.value]
                / (1.0 + commander_violation_tolerance)
            )
            consequence_cost = level.value * 0.1 * commander_escalation_awareness
            if desperation - consequence_cost > entry_threshold:
                self._set_level_internal(side, level, desperation, timestamp)
                return level

        # --- Check de-escalation ---
        if current.value > 0:
            exit_threshold = (
                self._config.entry_thresholds[current.value]
                * self._config.hysteresis_factor
            )
            if desperation < exit_threshold:
                new_level = EscalationLevel(current.value - 1)
                self._set_level_internal(side, new_level, desperation, timestamp)
                return new_level

        return None

    def get_level(self, side: str) -> EscalationLevel:
        """Return current escalation level for *side* (default CONVENTIONAL)."""
        return self._levels.get(side, EscalationLevel.CONVENTIONAL)

    def set_level(self, side: str, level: EscalationLevel) -> None:
        """Directly override escalation level for *side*."""
        self._levels[side] = level

    def is_authorized(self, level: EscalationLevel, side: str) -> bool:
        """Return True if *side*'s current level >= *level*."""
        return self.get_level(side) >= level

    # -- State protocol -----------------------------------------------------

    def get_state(self) -> dict:
        return {
            "config": self._config.model_dump(mode="json"),
            "levels": {s: lv.value for s, lv in sorted(self._levels.items())},
            "last_transition_time": {
                s: t.isoformat() if t is not None else None
                for s, t in sorted(self._last_transition_time.items())
            },
            "stalemate_duration_s": {
                s: float(v) for s, v in sorted(self._stalemate_duration_s.items())
            },
            "last_objective_counts": {
                s: int(v) for s, v in sorted(self._last_objective_counts.items())
            },
            "last_enemy_casualties": {
                s: int(v) for s, v in sorted(self._last_enemy_casualties.items())
            },
            "last_desperation": {
                s: float(v) for s, v in sorted(self._last_desperation.items())
            },
        }

    def set_state(self, state: dict) -> None:
        if not isinstance(state, dict):
            raise ValueError("EscalationLadder state must be a mapping")
        expected_keys = {
            "config",
            "levels",
            "last_transition_time",
            "stalemate_duration_s",
            "last_objective_counts",
            "last_enemy_casualties",
            "last_desperation",
        }
        if set(state) != expected_keys:
            missing = sorted(expected_keys - set(state))
            extra = sorted(set(state) - expected_keys)
            raise ValueError(
                f"EscalationLadder state keys mismatch (missing={missing}, extra={extra})",
            )
        persisted_config = EscalationLadderConfig.model_validate(state["config"])
        if persisted_config != self._config:
            raise ValueError(
                "EscalationLadder checkpoint config does not match runtime config",
            )

        raw_levels = state["levels"]
        raw_times = state["last_transition_time"]
        raw_stalemate = state["stalemate_duration_s"]
        raw_obj = state["last_objective_counts"]
        raw_cas = state["last_enemy_casualties"]
        raw_desp = state["last_desperation"]
        for name, mapping in (
            ("levels", raw_levels),
            ("last_transition_time", raw_times),
            ("stalemate_duration_s", raw_stalemate),
            ("last_objective_counts", raw_obj),
            ("last_enemy_casualties", raw_cas),
            ("last_desperation", raw_desp),
        ):
            if not isinstance(mapping, dict):
                raise ValueError(f"EscalationLadder state.{name} must be a mapping")

        levels: dict[str, EscalationLevel] = {}
        for side, value in raw_levels.items():
            if not isinstance(side, str) or type(value) is not int:
                raise ValueError(f"Invalid escalation level entry: {side!r}={value!r}")
            levels[side] = EscalationLevel(value)

        last_transition_time: dict[str, datetime | None] = {}
        for side, raw_ts in raw_times.items():
            if not isinstance(side, str):
                raise ValueError(f"Invalid transition side key: {side!r}")
            if raw_ts is None:
                last_transition_time[side] = None
            elif isinstance(raw_ts, str):
                last_transition_time[side] = datetime.fromisoformat(raw_ts)
            else:
                raise ValueError(f"Invalid transition timestamp for {side!r}: {raw_ts!r}")

        stalemate_duration_s: dict[str, float] = {}
        for side, value in raw_stalemate.items():
            if (
                not isinstance(side, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) < 0.0
            ):
                raise ValueError(f"Invalid stalemate_duration_s entry: {side!r}={value!r}")
            stalemate_duration_s[side] = float(value)

        last_objective_counts: dict[str, int] = {}
        for side, value in raw_obj.items():
            if not isinstance(side, str) or type(value) is not int or value < 0:
                raise ValueError(f"Invalid last_objective_counts entry: {side!r}={value!r}")
            last_objective_counts[side] = value

        last_enemy_casualties: dict[str, int] = {}
        for side, value in raw_cas.items():
            if not isinstance(side, str) or type(value) is not int or value < 0:
                raise ValueError(f"Invalid last_enemy_casualties entry: {side!r}={value!r}")
            last_enemy_casualties[side] = value

        last_desperation: dict[str, float] = {}
        for side, value in raw_desp.items():
            if (
                not isinstance(side, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or not 0.0 <= float(value) <= 1.0
            ):
                raise ValueError(f"Invalid last_desperation entry: {side!r}={value!r}")
            last_desperation[side] = float(value)

        self._levels = levels
        self._last_transition_time = last_transition_time
        self._stalemate_duration_s = stalemate_duration_s
        self._last_objective_counts = last_objective_counts
        self._last_enemy_casualties = last_enemy_casualties
        self._last_desperation = last_desperation

    # -- Internal -----------------------------------------------------------

    def _set_level_internal(
        self,
        side: str,
        new_level: EscalationLevel,
        desperation: float,
        timestamp: datetime,
    ) -> None:
        """Set level and publish event."""
        old_level = self.get_level(side)
        self._levels[side] = new_level
        self._last_transition_time[side] = timestamp

        self._event_bus.publish(EscalationLevelChangeEvent(
            timestamp=timestamp,
            source=ModuleId.ESCALATION,
            side=side,
            old_level=old_level.value,
            new_level=new_level.value,
            desperation_index=desperation,
        ))
        logger.info(
            "Escalation[%s]: %s -> %s (desperation=%.3f)",
            side, old_level.name, new_level.name, desperation,
        )
