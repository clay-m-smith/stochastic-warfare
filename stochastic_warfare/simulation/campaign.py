"""Campaign-level manager — strategic AI, reinforcements, supply.

Orchestrates strategic-tick logic: reinforcement arrivals, supply
network updates, strategic AI cycles, strategic movement, maintenance,
and engagement detection.  No domain logic — only sequencing.
"""

from __future__ import annotations

import copy
import enum
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.combat.events import DamageEvent
from stochastic_warfare.core.events import (
    Event,
    EventBus,
    ScriptedActionAttemptedEvent,
    ScriptedActionCommittedEvent,
    ScriptedActionFailedEvent,
)
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.events import (
    PersonnelCasualtyEvent,
    UnitDestroyedEvent,
    UnitDisabledEvent,
)
from stochastic_warfare.entities.personnel import CrewRole, InjuryState, PersonnelManager
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.movement.events import UnitMovedEvent
from stochastic_warfare.simulation.battle import (
    BattleContext, BattleManager,
    _should_hold_position,
)
from stochastic_warfare.simulation.force_builder import (
    RuntimeUnitSpec,
    UnitInstanceOverrides,
)
from stochastic_warfare.simulation.movement_diagnostics import (
    MOVEMENT_EPSILON_M,
    MovementDecision,
    MovementDiagnostics,
    MovementReason,
    MovementStage,
    resolve_movement_diagnostics_owner,
)
from stochastic_warfare.simulation.scenario import (
    ReinforcementConfig,
    ReinforcementUnitConfig,
    ScriptedEventConfig,
    _json_values_equal,
    register_dynamic_units,
)
from stochastic_warfare.simulation.scenario_config import (
    SCRIPTED_ACTION_CONFIG_TYPES,
    CasualtyPulseActionConfig,
    HBIEDDetonationActionConfig,
    UnitTeleportActionConfig,
    WPFireZoneActionConfig,
    canonical_scripted_action_key,
)

logger = get_logger(__name__)

RuntimeFailureHandler = Callable[[str, str, Exception], bool]


@dataclass(frozen=True)
class ReinforcementArrivedEvent(Event):
    """Published when reinforcement units arrive."""

    side: str = ""
    unit_count: int = 0
    unit_types: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class CampaignConfig(BaseModel):
    """Tuning parameters for the campaign manager."""

    engagement_detection_range_m: float = 15000.0
    strategic_ai_echelon: int = 9  # Corps+
    enable_maintenance: bool = True
    enable_supply_network: bool = True
    enable_strategic_movement: bool = True
    strategic_speed_fraction: float = 0.3
    defensive_sides: list[str] = []
    """Fraction of max_speed used during strategic march toward enemies."""


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ReinforcementEntry:
    """Tracks a scheduled reinforcement."""

    config: ReinforcementConfig
    wave_ordinal: int = 0
    arrived: bool = False
    actual_arrival_time_s: float = 0.0  # computed at setup (may differ from config)
    legacy_ids: bool = False


class ScriptedActionDisposition(str, enum.Enum):
    """Explicit lifecycle disposition for one authored scripted action."""

    PENDING = "pending"
    ATTEMPTED = "attempted"
    COMMITTED = "committed"
    FAILED = "failed"


@dataclass(frozen=True)
class ScriptedActionRecord:
    """Immutable lifecycle record for one bound scripted scenario action."""

    ordinal: int
    action_id: str
    event_type: str
    due_time_s: float
    disposition: ScriptedActionDisposition = ScriptedActionDisposition.PENDING
    attempt_count: int = 0
    last_attempt_time_s: float | None = None
    commit_time_s: float | None = None
    effect_receipt: dict[str, Any] | None = None
    failure_reason: str | None = None

    def to_state(self) -> dict[str, Any]:
        """Serialize this lifecycle record into canonical JSON-native state."""
        return {
            "ordinal": self.ordinal,
            "action_id": self.action_id,
            "event_type": self.event_type,
            "due_time_s": self.due_time_s,
            "disposition": self.disposition.value,
            "attempt_count": self.attempt_count,
            "last_attempt_time_s": self.last_attempt_time_s,
            "commit_time_s": self.commit_time_s,
            "effect_receipt": copy.deepcopy(self.effect_receipt),
            "failure_reason": self.failure_reason,
        }


@dataclass(frozen=True)
class CampaignStatePlan:
    """Validated, owner-bound campaign checkpoint commit plan."""

    owner_id: int
    schedule_binding: tuple[bool, str | None]
    entries: tuple[tuple[ReinforcementEntry, bool, float, bool], ...]
    script_records: tuple[ScriptedActionRecord, ...]

    @property
    def completed_scripts(self) -> tuple[int, ...]:
        """Sorted ordinals of committed scripted actions."""
        return tuple(
            rec.ordinal
            for rec in self.script_records
            if rec.disposition is ScriptedActionDisposition.COMMITTED
        )


def _canonical_action_declaration(ev: ScriptedEventConfig) -> dict[str, Any]:
    """Extract the exact typed fields consumed by dispatch without lossy coercion."""
    if type(ev) is HBIEDDetonationActionConfig:
        return {
            "action_id": ev.action_id,
            "event_type": ev.event_type,
            "obstacle_id": ev.obstacle_id,
            "obstacle_index": ev.obstacle_index,
            "target_unit_id": ev.target_unit_id,
            "time_s": ev.time_s,
        }
    if type(ev) is WPFireZoneActionConfig:
        return {
            "action_id": ev.action_id,
            "center": list(ev.center),
            "duration_s": ev.duration_s,
            "event_type": ev.event_type,
            "fuel_load": ev.fuel_load,
            "radius_m": ev.radius_m,
            "time_s": ev.time_s,
        }
    if type(ev) is UnitTeleportActionConfig:
        return {
            "action_id": ev.action_id,
            "event_type": ev.event_type,
            "position": list(ev.position),
            "time_s": ev.time_s,
            "unit_id": ev.unit_id,
        }
    if type(ev) is CasualtyPulseActionConfig:
        return {
            "action_id": ev.action_id,
            "casualties": ev.casualties,
            "event_type": ev.event_type,
            "time_s": ev.time_s,
            "unit_id": ev.unit_id,
        }
    raise ValueError("Invalid scripted event declaration")


def _schedule_digest(events: list[ScriptedEventConfig]) -> str:
    if not isinstance(events, list) or any(type(ev) not in SCRIPTED_ACTION_CONFIG_TYPES for ev in events):
        raise ValueError("Invalid scripted event declaration")
    seen_ids: set[str] = set()
    prev_key: tuple[float, str, str] | None = None
    declarations: list[dict[str, Any]] = []
    for ev in events:
        decl = _canonical_action_declaration(ev)
        if type(ev.action_id) is not str or not ev.action_id or ev.action_id != ev.action_id.strip():
            raise ValueError("Invalid scripted event action_id")
        if ev.action_id in seen_ids:
            raise ValueError(f"Duplicate scripted action_id {ev.action_id!r}")
        seen_ids.add(ev.action_id)
        order_key = canonical_scripted_action_key(ev)
        if prev_key is not None and order_key <= prev_key:
            raise ValueError("Scripted event schedule is not in canonical order")
        prev_key = order_key
        declarations.append(decl)
    try:
        payload = json.dumps(declarations, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid scripted event JSON") from exc
    if not _json_values_equal(declarations, json.loads(payload)):
        raise ValueError("Scripted event values must be JSON-native")
    return hashlib.sha256(payload.encode()).hexdigest()


def _is_strict_non_neg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_strict_pos_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _is_finite_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _is_trimmed_str(value: Any) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _is_position_triple(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 3 and all(_is_finite_number(c) for c in value)


def _validate_effect_receipt(
    action: ScriptedEventConfig,
    receipt: Any,
    *,
    commit_time_s: float,
) -> dict[str, Any]:
    """Strictly validate a scripted action's committed effect receipt."""
    if not isinstance(receipt, dict):
        raise ValueError("Scripted action effect_receipt must be a mapping")
    if receipt.get("action_type") != action.event_type:
        raise ValueError(
            f"Scripted action {action.action_id!r} effect_receipt action_type mismatch",
        )

    if isinstance(action, HBIEDDetonationActionConfig):
        expected_keys = {
            "action_type",
            "obstacle_id",
            "target_unit_id",
            "position",
            "blast_radius_m",
            "stress_spike",
            "route_denial_m",
        }
        if set(receipt) != expected_keys:
            raise ValueError("Invalid hbied_detonation effect_receipt keys")
        if not _is_trimmed_str(receipt["obstacle_id"]):
            raise ValueError("Invalid hbied_detonation receipt obstacle_id")
        if action.obstacle_id is not None and receipt["obstacle_id"] != action.obstacle_id:
            raise ValueError("hbied_detonation receipt obstacle_id disagrees with declaration")
        if receipt["target_unit_id"] != action.target_unit_id:
            raise ValueError("hbied_detonation receipt target_unit_id disagrees with declaration")
        if not _is_position_triple(receipt["position"]):
            raise ValueError("Invalid hbied_detonation receipt position")
        if (
            not _is_finite_number(receipt["blast_radius_m"])
            or float(receipt["blast_radius_m"]) <= 0.0
            or not _is_finite_number(receipt["stress_spike"])
            or float(receipt["stress_spike"]) < 0.0
            or not _is_finite_number(receipt["route_denial_m"])
            or float(receipt["route_denial_m"]) < 0.0
        ):
            raise ValueError("Invalid hbied_detonation receipt numeric fields")
        return {
            "action_type": "hbied_detonation",
            "obstacle_id": receipt["obstacle_id"],
            "target_unit_id": receipt["target_unit_id"],
            "position": [float(c) for c in receipt["position"]],
            "blast_radius_m": float(receipt["blast_radius_m"]),
            "stress_spike": float(receipt["stress_spike"]),
            "route_denial_m": float(receipt["route_denial_m"]),
        }

    if isinstance(action, WPFireZoneActionConfig):
        expected_keys = {
            "action_type",
            "zone_id",
            "center",
            "radius_m",
            "fuel_load",
            "duration_s",
            "ignition_time_s",
            "wind_speed_mps",
            "wind_dir_rad",
        }
        if set(receipt) != expected_keys:
            raise ValueError("Invalid wp_fire_zone effect_receipt keys")
        if not _is_trimmed_str(receipt["zone_id"]):
            raise ValueError("Invalid wp_fire_zone receipt zone_id")
        if not _is_position_triple(receipt["center"]):
            raise ValueError("Invalid wp_fire_zone receipt center")
        center_f = [float(c) for c in receipt["center"]]
        if center_f[0] != action.center[0] or center_f[1] != action.center[1]:
            raise ValueError("wp_fire_zone receipt center disagrees with declaration")
        if len(action.center) == 3 and center_f[2] != action.center[2]:
            raise ValueError("wp_fire_zone receipt altitude disagrees with declaration")
        if (
            not _is_finite_number(receipt["radius_m"])
            or float(receipt["radius_m"]) != action.radius_m
            or not _is_finite_number(receipt["fuel_load"])
            or float(receipt["fuel_load"]) != action.fuel_load
            or not _is_finite_number(receipt["duration_s"])
            or float(receipt["duration_s"]) != action.duration_s
            or not _is_finite_number(receipt["ignition_time_s"])
            or float(receipt["ignition_time_s"]) != commit_time_s
            or not _is_finite_number(receipt["wind_speed_mps"])
            or float(receipt["wind_speed_mps"]) < 0.0
            or not _is_finite_number(receipt["wind_dir_rad"])
        ):
            raise ValueError("Invalid wp_fire_zone receipt numeric fields")
        return {
            "action_type": "wp_fire_zone",
            "zone_id": receipt["zone_id"],
            "center": center_f,
            "radius_m": float(receipt["radius_m"]),
            "fuel_load": float(receipt["fuel_load"]),
            "duration_s": float(receipt["duration_s"]),
            "ignition_time_s": float(receipt["ignition_time_s"]),
            "wind_speed_mps": float(receipt["wind_speed_mps"]),
            "wind_dir_rad": float(receipt["wind_dir_rad"]),
        }

    if isinstance(action, UnitTeleportActionConfig):
        expected_keys = {
            "action_type",
            "unit_id",
            "from_position",
            "to_position",
            "distance_m",
        }
        if set(receipt) != expected_keys:
            raise ValueError("Invalid unit_teleport effect_receipt keys")
        if receipt["unit_id"] != action.unit_id:
            raise ValueError("unit_teleport receipt unit_id disagrees with declaration")
        if not _is_position_triple(receipt["from_position"]) or not _is_position_triple(receipt["to_position"]):
            raise ValueError("Invalid unit_teleport receipt positions")
        from_f = [float(c) for c in receipt["from_position"]]
        to_f = [float(c) for c in receipt["to_position"]]
        if to_f[0] != action.position[0] or to_f[1] != action.position[1]:
            raise ValueError("unit_teleport receipt to_position disagrees with declaration")
        if len(action.position) == 3 and to_f[2] != action.position[2]:
            raise ValueError("unit_teleport receipt altitude disagrees with declaration")
        if not _is_finite_number(receipt["distance_m"]) or float(receipt["distance_m"]) < 0.0:
            raise ValueError("Invalid unit_teleport receipt distance_m")
        expected_dist = math.sqrt(
            (to_f[0] - from_f[0]) ** 2
            + (to_f[1] - from_f[1]) ** 2
            + (to_f[2] - from_f[2]) ** 2
        )
        if abs(float(receipt["distance_m"]) - expected_dist) > 1e-6:
            raise ValueError("unit_teleport receipt distance_m disagrees with positions")
        return {
            "action_type": "unit_teleport",
            "unit_id": receipt["unit_id"],
            "from_position": from_f,
            "to_position": to_f,
            "distance_m": float(receipt["distance_m"]),
        }

    if isinstance(action, CasualtyPulseActionConfig):
        expected_keys = {
            "action_type",
            "unit_id",
            "requested_casualties",
            "applied_casualties",
            "affected_member_ids",
            "effective_personnel_before",
            "effective_personnel_after",
            "total_personnel",
            "status_before",
            "status_after",
            "morale_before",
            "morale_after",
        }
        if set(receipt) != expected_keys:
            raise ValueError("Invalid casualty_pulse effect_receipt keys")
        if receipt["unit_id"] != action.unit_id:
            raise ValueError("casualty_pulse receipt unit_id disagrees with declaration")
        req = receipt["requested_casualties"]
        applied = receipt["applied_casualties"]
        eff_before = receipt["effective_personnel_before"]
        eff_after = receipt["effective_personnel_after"]
        total = receipt["total_personnel"]
        member_ids = receipt["affected_member_ids"]
        if (
            not _is_strict_pos_int(req)
            or req != action.casualties
            or not _is_strict_pos_int(applied)
            or applied > req
            or not _is_strict_pos_int(total)
            or not _is_strict_pos_int(eff_before)
            or eff_before > total
            or not _is_strict_non_neg_int(eff_after)
            or eff_after != eff_before - applied
        ):
            raise ValueError("Invalid casualty_pulse receipt personnel counts")
        if (
            not isinstance(member_ids, list)
            or len(member_ids) != applied
            or any(not _is_trimmed_str(mid) for mid in member_ids)
            or len(set(member_ids)) != applied
        ):
            raise ValueError("Invalid casualty_pulse receipt affected_member_ids")
        valid_statuses = {status.name for status in UnitStatus}
        valid_morales = {state.name for state in MoraleState}
        if (
            receipt["status_before"] not in valid_statuses
            or receipt["status_before"] in {"DESTROYED", "SURRENDERED"}
            or receipt["status_after"] not in valid_statuses
            or (eff_after == 0 and receipt["status_after"] != UnitStatus.DESTROYED.name)
            or receipt["morale_before"] not in valid_morales
            or receipt["morale_after"] not in valid_morales
        ):
            raise ValueError("Invalid casualty_pulse receipt status or morale names")
        return {
            "action_type": "casualty_pulse",
            "unit_id": receipt["unit_id"],
            "requested_casualties": req,
            "applied_casualties": applied,
            "affected_member_ids": list(member_ids),
            "effective_personnel_before": eff_before,
            "effective_personnel_after": eff_after,
            "total_personnel": total,
            "status_before": receipt["status_before"],
            "status_after": receipt["status_after"],
            "morale_before": receipt["morale_before"],
            "morale_after": receipt["morale_after"],
        }

    raise ValueError(f"Unsupported scripted action type {type(action).__name__}")


# ---------------------------------------------------------------------------
# Campaign manager
# ---------------------------------------------------------------------------


class CampaignManager:
    """Manages campaign-level logic for strategic ticks.

    Parameters
    ----------
    event_bus : EventBus
        For publishing campaign events.
    rng : numpy.random.Generator
        Deterministic PRNG stream.
    config : CampaignConfig | None
        Tuning parameters.
    """

    def __init__(
        self,
        event_bus: EventBus,
        rng: np.random.Generator,
        config: CampaignConfig | None = None,
        *,
        movement_diagnostics: MovementDiagnostics | None = None,
        scripted_events: list[ScriptedEventConfig] | None = None,
    ) -> None:
        self._bus = event_bus
        self._rng = rng
        self._config = config or CampaignConfig()
        self._movement_diagnostics = movement_diagnostics
        self._schedule_bound = False
        self._schedule_digest: str | None = None
        self._script_declarations: tuple[ScriptedEventConfig, ...] = ()
        self._script_times: tuple[float, ...] = ()
        self._script_records: list[ScriptedActionRecord] = []
        if scripted_events is not None:
            self._bind_schedule(scripted_events)
        self._reinforcements: list[ReinforcementEntry] = []
        self._schedule_signature: list[dict[str, Any]] | None = None

    def _bind_schedule(self, declarations: list[ScriptedEventConfig]) -> None:
        self._schedule_digest = _schedule_digest(declarations) if declarations else None
        self._script_declarations = tuple(declarations)
        self._script_times = tuple(ev.time_s for ev in declarations)
        self._script_records = [
            ScriptedActionRecord(
                ordinal=idx,
                action_id=ev.action_id,
                event_type=ev.event_type,
                due_time_s=ev.time_s,
            )
            for idx, ev in enumerate(declarations)
        ]
        self._schedule_bound = True

    @property
    def scripted_schedule_digest(self) -> str | None:
        """Return the bound SHA-256 schedule digest, or ``None`` if empty."""
        return self._schedule_digest

    @property
    def scripted_action_records(self) -> tuple[ScriptedActionRecord, ...]:
        """Return immutable lifecycle records for all bound scripted actions."""
        return tuple(
            ScriptedActionRecord(
                ordinal=rec.ordinal,
                action_id=rec.action_id,
                event_type=rec.event_type,
                due_time_s=rec.due_time_s,
                disposition=rec.disposition,
                attempt_count=rec.attempt_count,
                last_attempt_time_s=rec.last_attempt_time_s,
                commit_time_s=rec.commit_time_s,
                effect_receipt=copy.deepcopy(rec.effect_receipt),
                failure_reason=rec.failure_reason,
            )
            for rec in self._script_records
        )

    def scripted_action_record(self, selector: str | int) -> ScriptedActionRecord:
        """Look up one scripted action lifecycle record by ``action_id`` or ordinal."""
        if type(selector) is int:
            if not (0 <= selector < len(self._script_records)):
                raise KeyError(f"Unknown scripted action ordinal {selector}")
            rec = self._script_records[selector]
        elif isinstance(selector, str):
            for candidate in self._script_records:
                if candidate.action_id == selector:
                    rec = candidate
                    break
            else:
                raise KeyError(f"Unknown scripted action_id {selector!r}")
        else:
            raise TypeError("selector must be an action_id str or ordinal int")
        return ScriptedActionRecord(
            ordinal=rec.ordinal,
            action_id=rec.action_id,
            event_type=rec.event_type,
            due_time_s=rec.due_time_s,
            disposition=rec.disposition,
            attempt_count=rec.attempt_count,
            last_attempt_time_s=rec.last_attempt_time_s,
            commit_time_s=rec.commit_time_s,
            effect_receipt=copy.deepcopy(rec.effect_receipt),
            failure_reason=rec.failure_reason,
        )

    def set_reinforcements(self, reinforcements: list[ReinforcementConfig]) -> None:
        """Initialize the reinforcement schedule.

        When a reinforcement has ``arrival_sigma > 0``, the actual arrival
        time is sampled from a log-normal distribution centered on the
        configured ``arrival_time_s``. Otherwise it matches exactly.  A
        manager's schedule is immutable after initialization; setting the
        same schedule again is an idempotent no-op that does not resample
        stochastic arrival times.
        """
        validated = [
            ReinforcementConfig.model_validate(
                reinforcement.model_dump(mode="python"),
            )
            for reinforcement in reinforcements
        ]
        signature = [
            reinforcement.model_dump(mode="json")
            for reinforcement in validated
        ]
        if self._schedule_signature is not None:
            if signature == self._schedule_signature:
                return
            raise ValueError(
                "Reinforcement schedule is already initialized with "
                "different topology",
            )

        rng_state = copy.deepcopy(self._rng.bit_generator.state)
        staged: list[ReinforcementEntry] = []
        try:
            for wave_ordinal, reinforcement in enumerate(validated):
                config = reinforcement.model_copy(deep=True)
                r = config
                sigma = getattr(r, "arrival_sigma", 0.0)
                if sigma > 0:
                    actual = (
                        r.arrival_time_s
                        * float(self._rng.lognormal(0, sigma))
                    )
                else:
                    actual = r.arrival_time_s
                if not math.isfinite(actual) or actual < 0.0:
                    raise ValueError(
                        "Reinforcement arrival sampling produced a non-finite "
                        f"time at wave {wave_ordinal}",
                    )
                staged.append(
                    ReinforcementEntry(
                        config=r,
                        wave_ordinal=wave_ordinal,
                        actual_arrival_time_s=actual,
                    )
                )
        except Exception:
            self._rng.bit_generator.state = rng_state
            raise
        self._reinforcements = staged
        self._schedule_signature = copy.deepcopy(signature)

    @property
    def supply_network_enabled(self) -> bool:
        """Whether configured logistics may update routes and resupply."""
        return self._config.enable_supply_network

    @property
    def maintenance_enabled(self) -> bool:
        """Whether the runtime-owned maintenance cadence is enabled."""
        return self._config.enable_maintenance

    # ── Strategic tick ──────────────────────────────────────────────

    def update_strategic(
        self,
        ctx: Any,  # SimulationContext
        dt: float,
        *,
        stage: MovementStage = MovementStage.STRATEGIC,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> None:
        """Execute one strategic tick.

        Sequences strategic AI → movement → era-specific work → engagement
        detection. Reinforcements, maintenance, and the all-resolution
        logistics cadence are
        sequenced by :class:`SimulationEngine` before resolution-specific work.

        Parameters
        ----------
        ctx:
            SimulationContext with all engines and state.
        dt:
            Tick duration in seconds.
        failure_handler:
            Optional degraded-runtime boundary.  The callback returns
            ``True`` only when the failure was recorded and may be
            suppressed; without one, subsystem failures propagate.
        """
        timestamp = ctx.clock.current_time

        # 1. Strategic AI OODA cycles (corps/theater commanders)
        if ctx.ooda_engine is not None:
            ctx.ooda_engine.update(dt, ts=timestamp)

        # 2. Strategic movement — march toward nearest enemy
        if self._config.enable_strategic_movement:
            self._execute_strategic_movement(ctx, dt, stage=stage)

        # 3. Phase 54: era-specific strategic engine updates
        era = ctx.era_runtime_contract.era.value
        if era == "ww2":
            # Phase 54a: convoy updates
            convoy_eng = getattr(ctx, "convoy_engine", None)
            if convoy_eng is not None:
                try:
                    for cid in list(getattr(convoy_eng, "_convoys", {}).keys()):
                        convoy_eng.update_convoy(cid, dt)
                except Exception as exc:
                    if failure_handler is None or not failure_handler(
                        "logistics.convoy",
                        "update",
                        exc,
                    ):
                        raise

            # Phase 54a: strategic bombing target regeneration
            sb_eng = getattr(ctx, "strategic_bombing_engine", None)
            if sb_eng is not None:
                try:
                    sb_eng.apply_target_regeneration(dt)
                except Exception as exc:
                    if failure_handler is None or not failure_handler(
                        "combat.strategic_bombing",
                        "apply_target_regeneration",
                        exc,
                    ):
                        raise

        elif era == "napoleonic":
            # Phase 54c: foraging zone recovery
            foraging_eng = getattr(ctx, "foraging_engine", None)
            if foraging_eng is not None:
                try:
                    dt_days = dt / 86400.0
                    foraging_eng.update_recovery(dt_days)
                except Exception as exc:
                    if failure_handler is None or not failure_handler(
                        "logistics.foraging",
                        "update_recovery",
                        exc,
                    ):
                        raise

        elif era == "ancient_medieval":
            # Phase 54d: siege advancement
            siege_eng = getattr(ctx, "siege_engine", None)
            if siege_eng is not None:
                try:
                    for sid in list(getattr(siege_eng, "_sieges", {}).keys()):
                        siege_eng.advance_day(sid)
                        siege_eng.check_starvation(sid)
                        # Phase 66b: assault and sally wiring
                        _siege_state = getattr(siege_eng, "_sieges", {}).get(sid)
                        if _siege_state is not None:
                            _phase = _siege_state.phase
                            from stochastic_warfare.combat.siege import SiegePhase
                            if _phase == SiegePhase.BREACH:
                                siege_eng.attempt_assault(sid)
                            siege_eng.sally_sortie(sid)
                except Exception as exc:
                    if failure_handler is None or not failure_handler(
                        "combat.siege",
                        "advance",
                        exc,
                    ):
                        raise

    # ── Strategic movement ───────────────────────────────────────────

    def _execute_strategic_movement(
        self,
        ctx: Any,
        dt: float,
        *,
        stage: MovementStage = MovementStage.STRATEGIC,
    ) -> None:
        """Move units toward nearest enemy at strategic march speed.

        During strategic resolution, units advance toward the closest
        opposing force at a fraction of their max speed (configured by
        ``strategic_speed_fraction``).  This models operational-level
        maneuver to contact.
        """
        if not isinstance(stage, MovementStage):
            raise ValueError("campaign movement stage must be a MovementStage")
        diagnostics, diagnostic_tick = resolve_movement_diagnostics_owner(
            ctx,
            self._movement_diagnostics,
            boundary="CampaignManager",
        )

        units_by_side = ctx.units_by_side
        sides = list(units_by_side.keys())
        speed_frac = self._config.strategic_speed_fraction
        movement_decisions: list[MovementDecision] = []

        def _observe(
            unit: Unit,
            reason: MovementReason,
            pre_position: Position,
            *,
            attempted_m: float = 0.0,
        ) -> None:
            movement_decisions.append(MovementDecision(
                unit_id=unit.entity_id,
                side=unit.side,
                reason=reason,
                attempted_m=attempted_m,
                pre_position=pre_position,
                post_position=unit.position,
            ))

        # Sides that should hold position (from config or scenario calibration)
        defensive = set(self._config.defensive_sides)
        cal_defensive = getattr(ctx, "calibration", {}).get("defensive_sides", [])
        if cal_defensive:
            defensive.update(cal_defensive)

        uw_strat = getattr(ctx, "unconventional_engine", None)
        conceal_excluded = (
            uw_strat.combat_excluded_unit_ids()
            if uw_strat is not None and hasattr(uw_strat, "combat_excluded_unit_ids")
            else frozenset()
        )

        for side in sides:
            if side in defensive:
                for unit in units_by_side[side]:
                    _observe(
                        unit,
                        (
                            MovementReason.DEFENSIVE_HOLD
                            if (unit.status == UnitStatus.ACTIVE and unit.entity_id not in conceal_excluded)
                            else MovementReason.INACTIVE
                        ),
                        unit.position,
                    )
                continue

            active_own = [
                u
                for u in units_by_side[side]
                if u.status == UnitStatus.ACTIVE and u.entity_id not in conceal_excluded
            ]
            if not active_own:
                for unit in units_by_side[side]:
                    _observe(
                        unit,
                        MovementReason.INACTIVE,
                        unit.position,
                    )
                continue

            # Build enemy position list across all opposing sides
            enemies: list[Unit] = []
            for other_side in sides:
                if other_side != side:
                    enemies.extend(
                        u
                        for u in units_by_side[other_side]
                        if u.status == UnitStatus.ACTIVE and u.entity_id not in conceal_excluded
                    )
            if not enemies:
                for unit in units_by_side[side]:
                    _observe(
                        unit,
                        (
                            MovementReason.NO_TARGET
                            if (unit.status == UnitStatus.ACTIVE and unit.entity_id not in conceal_excluded)
                            else MovementReason.INACTIVE
                        ),
                        unit.position,
                    )
                continue

            for unit in units_by_side[side]:
                if unit.status != UnitStatus.ACTIVE or unit.entity_id in conceal_excluded:
                    _observe(
                        unit,
                        MovementReason.INACTIVE,
                        unit.position,
                    )

            # Precompute exact enemy centroid (preserving Python sum order) and
            # nearest-enemy lookup structures once per side.
            enemy_e = [e.position.easting for e in enemies]
            enemy_n = [e.position.northing for e in enemies]
            n_enemies = len(enemies)
            enemy_cx = sum(enemy_e) / n_enemies
            enemy_cy = sum(enemy_n) / n_enemies
            use_vector_nearest = n_enemies >= 16
            if use_vector_nearest:
                enemy_e_arr = np.asarray(enemy_e, dtype=np.float64)
                enemy_n_arr = np.asarray(enemy_n, dtype=np.float64)
                dx_buf = np.empty(n_enemies, dtype=np.float64)
                dy_buf = np.empty(n_enemies, dtype=np.float64)
                enemy_coords: tuple[tuple[float, float], ...] = ()
            else:
                enemy_e_arr = None
                enemy_n_arr = None
                dx_buf = None
                dy_buf = None
                enemy_coords = tuple(zip(enemy_e, enemy_n))

            n_own = len(active_own)
            if n_own > 1:
                own_e = [ou.position.easting for ou in active_own]
                own_n = [ou.position.northing for ou in active_own]
            else:
                own_e = []
                own_n = []

            sqrt = math.sqrt
            for own_idx, u in enumerate(active_own):
                pre_position = u.position
                # Emplaced / air-defense units hold position
                if _should_hold_position(u):
                    _observe(
                        u,
                        MovementReason.EMPLACED_HOLD,
                        pre_position,
                    )
                    continue

                effective_speed = u.max_speed * speed_frac
                if effective_speed <= 0:
                    _observe(
                        u,
                        MovementReason.RESOURCE_BLOCKED,
                        pre_position,
                    )
                    continue

                # Blend centroid + nearest enemy for movement target
                ux = pre_position.easting
                uy = pre_position.northing
                if use_vector_nearest:
                    assert enemy_e_arr is not None and enemy_n_arr is not None
                    assert dx_buf is not None and dy_buf is not None
                    np.subtract(enemy_e_arr, ux, out=dx_buf)
                    np.subtract(enemy_n_arr, uy, out=dy_buf)
                    np.multiply(dx_buf, dx_buf, out=dx_buf)
                    np.multiply(dy_buf, dy_buf, out=dy_buf)
                    np.add(dx_buf, dy_buf, out=dx_buf)
                    nearest_idx = int(np.argmin(dx_buf))
                    nx = enemy_e[nearest_idx]
                    ny = enemy_n[nearest_idx]
                else:
                    best_dist_sq = float("inf")
                    nx = enemy_cx
                    ny = enemy_cy
                    for ex, ey in enemy_coords:
                        edx = ex - ux
                        edy = ey - uy
                        d2 = edx * edx + edy * edy
                        if d2 < best_dist_sq:
                            best_dist_sq = d2
                            nx = ex
                            ny = ey
                tx = enemy_cx * 0.5 + nx * 0.5
                ty = enemy_cy * 0.5 + ny * 0.5
                dx = tx - ux
                dy = ty - uy
                dist = sqrt(dx * dx + dy * dy)
                if dist < 1.0:
                    _observe(u, MovementReason.NO_TARGET, pre_position)
                    continue

                # Perpendicular offset to maintain formation spacing
                if n_own > 1:
                    own_cx = sum(own_e) / n_own
                    own_cy = sum(own_n) / n_own
                    lat_dx = ux - own_cx
                    lat_dy = uy - own_cy
                    perp_x, perp_y = -dy / dist, dx / dist
                    lat_proj = lat_dx * perp_x + lat_dy * perp_y
                    tx += perp_x * lat_proj
                    ty += perp_y * lat_proj
                    dx = tx - ux
                    dy = ty - uy
                    dist = sqrt(dx * dx + dy * dy)
                    if dist < 1.0:
                        _observe(u, MovementReason.NO_TARGET, pre_position)
                        continue

                move_dist = min(effective_speed * dt, dist)
                scale = move_dist / dist
                new_e = ux + dx * scale
                new_n = uy + dy * scale
                object.__setattr__(
                    u, "position",
                    Position(easting=new_e, northing=new_n,
                             altitude=pre_position.altitude),
                )
                if n_own > 1:
                    own_e[own_idx] = new_e
                    own_n[own_idx] = new_n
                _observe(
                    u,
                    (
                        MovementReason.MOVED
                        if move_dist > MOVEMENT_EPSILON_M
                        else MovementReason.RESOURCE_BLOCKED
                    ),
                    pre_position,
                    attempted_m=(
                        move_dist
                        if move_dist > MOVEMENT_EPSILON_M
                        else 0.0
                    ),
                )

        if diagnostics is not None:
            assert diagnostic_tick is not None
            diagnostics.record_batch(
                engine_tick=diagnostic_tick,
                stage=stage,
                battle_id="",
                decisions=movement_decisions,
            )

    # ── Reinforcements ──────────────────────────────────────────────

    def check_reinforcements(
        self,
        ctx: Any,
        elapsed_s: float,
    ) -> list[Unit]:
        """Check reinforcement schedule and spawn arriving units.

        Returns newly created units (already positioned).
        """
        new_units: list[Unit] = []

        for entry in self._reinforcements:
            if entry.arrived:
                continue
            if elapsed_s >= entry.actual_arrival_time_s:
                clock = getattr(ctx, "clock", None)
                if clock is None:
                    raise RuntimeError(
                        "Reinforcement arrival requires a simulation clock",
                    )
                timestamp = clock.current_time
                entities_rng = ctx.rng_manager.get_stream(
                    ModuleId.ENTITIES,
                )
                rng_state = copy.deepcopy(
                    entities_rng.bit_generator.state,
                )
                try:
                    units = self._spawn_reinforcements(
                        ctx,
                        entry,
                    )
                    register_dynamic_units(ctx, units)
                except Exception:
                    entities_rng.bit_generator.state = rng_state
                    raise

                entry.legacy_ids = False
                entry.arrived = True
                new_units.extend(units)
                logger.info(
                    "Reinforcements arrived: %d units for %s at t=%.0fs",
                    len(units), entry.config.side, elapsed_s,
                )
                self._bus.publish(ReinforcementArrivedEvent(
                    timestamp=timestamp,
                    source=ModuleId.CORE,
                    side=entry.config.side,
                    unit_count=len(units),
                    unit_types=tuple(u.unit_type for u in units),
                ))

        return new_units

    def _spawn_reinforcements(
        self,
        ctx: Any,
        entry: ReinforcementEntry,
    ) -> list[Unit]:
        """Stage every unit in one reinforcement wave."""
        if ctx.force_builder is None:
            raise RuntimeError(
                "Cannot create reinforcements without the production "
                "RuntimeForceBuilder",
            )

        config = entry.config
        spawn_x = config.position[0] if len(config.position) > 0 else 0.0
        spawn_y = config.position[1] if len(config.position) > 1 else 0.0
        spawn_z = config.position[2] if len(config.position) > 2 else 0.0

        specs: list[RuntimeUnitSpec] = []
        for unit_idx, eid, unit_cfg in self._reinforcement_unit_specs(entry):
            if unit_cfg.overrides:
                raise ValueError(
                    "reinforcement unit overrides are not supported",
                )
            offset_y = unit_idx * 50.0
            pos = Position(spawn_x, spawn_y + offset_y, spawn_z)
            specs.append(RuntimeUnitSpec(
                unit_type=unit_cfg.unit_type,
                entity_id=eid,
                position=pos,
                side=config.side,
                overrides=UnitInstanceOverrides(),
            ))

        return ctx.force_builder.build_units(tuple(specs))

    @staticmethod
    def _reinforcement_unit_specs(
        entry: ReinforcementEntry,
        *,
        legacy_ids: bool = False,
    ) -> list[tuple[int, str, ReinforcementUnitConfig]]:
        """Return stable unit identities for one configured wave."""
        specs: list[tuple[int, str, ReinforcementUnitConfig]] = []
        unit_idx = 0
        for unit_config in entry.config.units:
            for _ in range(unit_config.count):
                if legacy_ids:
                    entity_id = (
                        f"reinforce_{entry.config.side}_"
                        f"{unit_config.unit_type}_{unit_idx:04d}"
                    )
                else:
                    entity_id = (
                        f"reinforce_{entry.config.side}_"
                        f"{entry.wave_ordinal:04d}_"
                        f"{unit_config.unit_type}_{unit_idx:04d}"
                    )
                specs.append((unit_idx, entity_id, unit_config))
                unit_idx += 1
        return specs

    # ── Scripted actions (Phase 132 / REM-045) ───────────────────────

    def validate_scripted_events(self, ctx: Any) -> None:
        """Pin both the declared and dispatched schedule, including canonical order."""
        dispatched = ctx.scripted_events
        declared = getattr(getattr(ctx, "config", None), "scripted_events", dispatched)
        if not self._schedule_bound:
            # A standalone manager may receive its first schedule via ctx.
            # Factory engines always pin even an explicitly empty list at init.
            self._bind_schedule(declared)
        for events in (declared, dispatched):
            if self._schedule_digest is None and isinstance(events, list) and not events:
                continue
            if _schedule_digest(events) != self._schedule_digest:
                raise ValueError("Scripted event schedule changed after loading")

    def retry_failed_scripted_actions(
        self,
        ctx: Any,
        elapsed_s: float,
        *,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> int:
        """Explicitly re-attempt due actions currently in ``FAILED`` disposition."""
        return self.check_scripted_events(
            ctx,
            elapsed_s,
            failure_handler=failure_handler,
            retry_failed=True,
        )

    def check_scripted_events(
        self,
        ctx: Any,
        elapsed_s: float,
        *,
        failure_handler: RuntimeFailureHandler | None = None,
        retry_failed: bool = False,
    ) -> int:
        """Execute due typed scripted actions with fail-closed exact-once semantics.

        Each due action transitions ``pending -> attempted -> committed`` on
        full atomic effect commit, or ``pending -> attempted -> failed`` with
        complete rollback on error. Failed actions are never marked completed;
        automatic tick checks do not re-attempt ``failed`` actions unless
        ``retry_failed=True`` is explicitly requested.
        """
        if not _is_finite_number(elapsed_s) or float(elapsed_s) < 0.0:
            raise ValueError("elapsed_s must be finite and non-negative")
        logical_elapsed_s = float(elapsed_s)
        events = getattr(ctx, "scripted_events", None)
        if events is None and not self._schedule_bound:
            return 0
        self.validate_scripted_events(ctx)
        if not events:
            return 0
        clock = getattr(ctx, "clock", None)
        if clock is None:
            raise RuntimeError("Scripted action execution requires a SimulationClock")
        ts = clock.current_time
        bus = getattr(ctx, "event_bus", None) or self._bus
        assert self._schedule_digest is not None

        committed_count = 0
        for idx, ev in enumerate(events):
            record = self._script_records[idx]
            if record.disposition is ScriptedActionDisposition.COMMITTED:
                continue
            if record.disposition is ScriptedActionDisposition.FAILED and not retry_failed:
                continue
            if record.disposition is ScriptedActionDisposition.ATTEMPTED:
                raise RuntimeError(
                    f"Scripted action {record.action_id!r} has an uncommitted in-flight attempt",
                )
            if logical_elapsed_s < ev.time_s:
                continue

            attempt_number = record.attempt_count + 1
            self._script_records[idx] = ScriptedActionRecord(
                ordinal=record.ordinal,
                action_id=record.action_id,
                event_type=record.event_type,
                due_time_s=record.due_time_s,
                disposition=ScriptedActionDisposition.ATTEMPTED,
                attempt_count=attempt_number,
                last_attempt_time_s=logical_elapsed_s,
                commit_time_s=None,
                effect_receipt=None,
                failure_reason=None,
            )
            try:
                bus.publish(
                    ScriptedActionAttemptedEvent(
                        timestamp=ts,
                        source=ModuleId.CORE,
                        schedule_sha256=self._schedule_digest,
                        ordinal=idx,
                        action_id=ev.action_id,
                        action_type=ev.event_type,
                        due_time_s=ev.time_s,
                        attempt_time_s=logical_elapsed_s,
                        attempt_number=attempt_number,
                    ),
                )
                raw_receipt = self._dispatch_scripted_event(
                    ctx,
                    ev,
                    idx,
                    elapsed_s=logical_elapsed_s,
                    timestamp=ts,
                )
                receipt = _validate_effect_receipt(
                    ev,
                    raw_receipt,
                    commit_time_s=logical_elapsed_s,
                )
            except Exception as exc:
                exc_name = type(exc).__name__.strip() or "Exception"
                detail = str(exc).strip()
                failure_reason = f"{exc_name}: {detail}" if detail else exc_name
                self._script_records[idx] = ScriptedActionRecord(
                    ordinal=record.ordinal,
                    action_id=record.action_id,
                    event_type=record.event_type,
                    due_time_s=record.due_time_s,
                    disposition=ScriptedActionDisposition.FAILED,
                    attempt_count=attempt_number,
                    last_attempt_time_s=logical_elapsed_s,
                    commit_time_s=None,
                    effect_receipt=None,
                    failure_reason=failure_reason,
                )
                bus.publish_collecting(
                    ScriptedActionFailedEvent(
                        timestamp=ts,
                        source=ModuleId.CORE,
                        schedule_sha256=self._schedule_digest,
                        ordinal=idx,
                        action_id=ev.action_id,
                        action_type=ev.event_type,
                        due_time_s=ev.time_s,
                        attempt_time_s=logical_elapsed_s,
                        attempt_number=attempt_number,
                        error_type=exc_name,
                        error_message=detail,
                        rolled_back=True,
                    ),
                )
                if failure_handler is None or not failure_handler(
                    "simulation.campaign",
                    "dispatch_scripted_event",
                    exc,
                ):
                    raise
                continue

            self._script_records[idx] = ScriptedActionRecord(
                ordinal=record.ordinal,
                action_id=record.action_id,
                event_type=record.event_type,
                due_time_s=record.due_time_s,
                disposition=ScriptedActionDisposition.COMMITTED,
                attempt_count=attempt_number,
                last_attempt_time_s=logical_elapsed_s,
                commit_time_s=logical_elapsed_s,
                effect_receipt=copy.deepcopy(receipt),
                failure_reason=None,
            )
            pub_errors = bus.publish_collecting(
                ScriptedActionCommittedEvent(
                    timestamp=ts,
                    source=ModuleId.CORE,
                    schedule_sha256=self._schedule_digest,
                    ordinal=idx,
                    action_id=ev.action_id,
                    action_type=ev.event_type,
                    due_time_s=ev.time_s,
                    commit_time_s=logical_elapsed_s,
                    attempt_number=attempt_number,
                    effect_receipt=copy.deepcopy(receipt),
                ),
            )
            if pub_errors:
                raise pub_errors[0]
            committed_count += 1
            logger.info(
                "Scripted action committed: idx=%d id=%s type=%s t=%.0fs",
                idx,
                ev.action_id,
                ev.event_type,
                logical_elapsed_s,
            )
        return committed_count

    def _dispatch_scripted_event(
        self,
        ctx: Any,
        ev: ScriptedEventConfig,
        idx: int,
        *,
        elapsed_s: float | None = None,
        timestamp: datetime | None = None,
    ) -> dict[str, Any]:
        """Dispatch one typed scripted action through authoritative lifecycle owners."""
        clock = getattr(ctx, "clock", None)
        if clock is None:
            raise RuntimeError("Scripted action dispatch requires a SimulationClock")
        ts = clock.current_time if timestamp is None else timestamp
        logical_elapsed_s = (
            clock.elapsed.total_seconds() if elapsed_s is None else float(elapsed_s)
        )
        bus = getattr(ctx, "event_bus", None) or self._bus

        if isinstance(ev, HBIEDDetonationActionConfig):
            return self._execute_hbied_detonation(ctx, ev, timestamp=ts)
        if isinstance(ev, WPFireZoneActionConfig):
            return self._execute_wp_fire_zone(ctx, ev, elapsed_s=logical_elapsed_s)
        if isinstance(ev, UnitTeleportActionConfig):
            return self._execute_unit_teleport(ctx, ev, bus=bus, timestamp=ts)
        if isinstance(ev, CasualtyPulseActionConfig):
            return self._execute_casualty_pulse(
                ctx,
                ev,
                bus=bus,
                elapsed_s=logical_elapsed_s,
                timestamp=ts,
            )
        raise ValueError(f"Unsupported scripted action type: {type(ev).__name__}")

    def _execute_hbied_detonation(
        self,
        ctx: Any,
        ev: HBIEDDetonationActionConfig,
        *,
        timestamp: datetime,
    ) -> dict[str, Any]:
        from stochastic_warfare.combat.unconventional import (
            UnconventionalWarfareEngine,
        )

        uw_eng = getattr(ctx, "unconventional_engine", None)
        if not isinstance(uw_eng, UnconventionalWarfareEngine):
            raise RuntimeError(
                f"hbied_detonation {ev.action_id!r} requires an UnconventionalWarfareEngine owner",
            )
        if ev.obstacle_index is not None:
            ids = getattr(ctx, "initial_ied_obstacle_ids", None)
            expected_len = len(getattr(getattr(ctx, "config", None), "initial_ieds", ()))
            if not isinstance(ids, list) or (expected_len and len(ids) != expected_len):
                raise RuntimeError("Context initial_ied_obstacle_ids topology is invalid")
            if not (0 <= ev.obstacle_index < len(ids)):
                raise ValueError(
                    f"hbied_detonation {ev.action_id!r} obstacle_index "
                    f"{ev.obstacle_index} out of range",
                )
            obstacle_id = ids[ev.obstacle_index]
        else:
            assert ev.obstacle_id is not None
            obstacle_id = ev.obstacle_id

        unit = self._find_unit(ctx, ev.target_unit_id)
        if unit is None:
            raise ValueError(
                f"hbied_detonation {ev.action_id!r} references unknown unit {ev.target_unit_id!r}",
            )
        ied = uw_eng.get_ied(obstacle_id)
        if ied is None:
            raise ValueError(
                f"hbied_detonation {ev.action_id!r} references unknown obstacle {obstacle_id!r}",
            )
        if ied.get("subtype") != "hbied":
            raise ValueError(
                f"hbied_detonation {ev.action_id!r} obstacle {obstacle_id!r} "
                f"has subtype {ied.get('subtype')!r}, expected 'hbied'",
            )
        if not ied.get("active", False):
            raise RuntimeError(
                f"hbied_detonation {ev.action_id!r} obstacle {obstacle_id!r} is already inactive",
            )

        uw_state_before = uw_eng.get_state()
        try:
            result = uw_eng.detonate_ied(obstacle_id, unit.entity_id, timestamp=timestamp)
        except Exception:
            uw_eng.set_state(uw_state_before)
            raise

        return {
            "action_type": "hbied_detonation",
            "obstacle_id": obstacle_id,
            "target_unit_id": unit.entity_id,
            "position": [
                float(result.position.easting),
                float(result.position.northing),
                float(result.position.altitude),
            ],
            "blast_radius_m": float(result.blast_radius_m),
            "stress_spike": float(result.stress_spike),
            "route_denial_m": float(result.route_denial),
        }

    def _execute_wp_fire_zone(
        self,
        ctx: Any,
        ev: WPFireZoneActionConfig,
        *,
        elapsed_s: float,
    ) -> dict[str, Any]:
        from stochastic_warfare.combat.damage import IncendiaryDamageEngine

        inc_eng = getattr(ctx, "incendiary_engine", None)
        if not isinstance(inc_eng, IncendiaryDamageEngine):
            raise RuntimeError(
                f"wp_fire_zone {ev.action_id!r} requires an IncendiaryDamageEngine owner",
            )
        self._require_in_terrain_extent(ctx, ev.action_id, "center", ev.center)
        weather = getattr(ctx, "weather_engine", None)
        wind_speed_mps = 0.0
        wind_dir_rad = 0.0
        if weather is not None:
            wind = weather.current.wind
            wind_speed_mps = float(wind.speed)
            wind_dir_rad = float(wind.direction)
            if not math.isfinite(wind_speed_mps) or wind_speed_mps < 0.0 or not math.isfinite(wind_dir_rad):
                raise RuntimeError("WeatherEngine reported invalid wind parameters")

        alt = float(ev.center[2]) if len(ev.center) == 3 else 0.0
        pos = Position(float(ev.center[0]), float(ev.center[1]), alt)
        inc_state_before = inc_eng.get_state()
        try:
            zone = inc_eng.create_fire_zone(
                position=pos,
                radius_m=ev.radius_m,
                fuel_load=ev.fuel_load,
                wind_speed_mps=wind_speed_mps,
                wind_dir_rad=wind_dir_rad,
                duration_s=ev.duration_s,
                timestamp=elapsed_s,
            )
        except Exception:
            inc_eng.set_state(inc_state_before)
            raise

        return {
            "action_type": "wp_fire_zone",
            "zone_id": zone.zone_id,
            "center": [
                float(zone.center.easting),
                float(zone.center.northing),
                float(zone.center.altitude),
            ],
            "radius_m": float(zone.radius_m),
            "fuel_load": float(zone.fuel_load),
            "duration_s": float(zone.duration_s),
            "ignition_time_s": float(zone.ignition_time_s),
            "wind_speed_mps": wind_speed_mps,
            "wind_dir_rad": wind_dir_rad,
        }

    def _execute_unit_teleport(
        self,
        ctx: Any,
        ev: UnitTeleportActionConfig,
        *,
        bus: EventBus,
        timestamp: datetime,
    ) -> dict[str, Any]:
        unit = self._find_unit(ctx, ev.unit_id)
        if unit is None:
            if self._is_suspended_in_aggregate(ctx, ev.unit_id):
                raise RuntimeError(
                    f"unit_teleport {ev.action_id!r} cannot relocate aggregated unit {ev.unit_id!r}",
                )
            raise ValueError(
                f"unit_teleport {ev.action_id!r} references unknown unit {ev.unit_id!r}",
            )
        if unit.status is not UnitStatus.ACTIVE:
            raise RuntimeError(
                f"unit_teleport {ev.action_id!r} cannot relocate unit "
                f"{unit.entity_id!r} with status {unit.status.name}",
            )
        self._require_in_terrain_extent(ctx, ev.action_id, "position", ev.position)
        diagnostics, _ = resolve_movement_diagnostics_owner(
            ctx,
            self._movement_diagnostics,
            boundary="CampaignManager",
        )
        if diagnostics is not None:
            # Verify the unit belongs to the live registered movement topology.
            diagnostics.get_unit(unit.entity_id)

        pre_position = unit.position
        pre_heading = unit.heading
        alt = float(ev.position[2]) if len(ev.position) == 3 else float(pre_position.altitude)
        new_pos = Position(float(ev.position[0]), float(ev.position[1]), alt)
        dx = new_pos.easting - pre_position.easting
        dy = new_pos.northing - pre_position.northing
        dz = new_pos.altitude - pre_position.altitude
        distance_m = math.sqrt(dx * dx + dy * dy + dz * dz)
        new_heading = math.atan2(dx, dy) % (2.0 * math.pi) if (dx != 0.0 or dy != 0.0) else pre_heading

        agg_eng = getattr(ctx, "aggregation_engine", None)
        try:
            unit.position = new_pos
            unit.heading = new_heading
            if agg_eng is not None and getattr(agg_eng, "active_aggregates", None):
                agg_eng.sync_proxy_positions(ctx)
            bus.publish(
                UnitMovedEvent(
                    timestamp=timestamp,
                    source=ModuleId.MOVEMENT,
                    unit_id=unit.entity_id,
                    from_pos=pre_position,
                    to_pos=new_pos,
                    distance=distance_m,
                    duration=0.0,
                ),
            )
        except Exception:
            unit.position = pre_position
            unit.heading = pre_heading
            if agg_eng is not None and getattr(agg_eng, "active_aggregates", None):
                agg_eng.sync_proxy_positions(ctx)
            raise

        return {
            "action_type": "unit_teleport",
            "unit_id": unit.entity_id,
            "from_position": [
                float(pre_position.easting),
                float(pre_position.northing),
                float(pre_position.altitude),
            ],
            "to_position": [
                float(new_pos.easting),
                float(new_pos.northing),
                float(new_pos.altitude),
            ],
            "distance_m": float(distance_m),
        }

    def _execute_casualty_pulse(
        self,
        ctx: Any,
        ev: CasualtyPulseActionConfig,
        *,
        bus: EventBus,
        elapsed_s: float,
        timestamp: datetime,
    ) -> dict[str, Any]:
        unit = self._find_unit(ctx, ev.unit_id)
        if unit is None:
            if self._is_suspended_in_aggregate(ctx, ev.unit_id):
                raise RuntimeError(
                    f"casualty_pulse {ev.action_id!r} cannot target aggregated unit {ev.unit_id!r}",
                )
            raise ValueError(
                f"casualty_pulse {ev.action_id!r} references unknown unit {ev.unit_id!r}",
            )
        if unit.status in (UnitStatus.DESTROYED, UnitStatus.SURRENDERED):
            raise RuntimeError(
                f"casualty_pulse {ev.action_id!r} cannot target terminal unit "
                f"{unit.entity_id!r} with status {unit.status.name}",
            )
        if not unit.personnel:
            raise RuntimeError(
                f"casualty_pulse {ev.action_id!r} target unit {unit.entity_id!r} has no personnel roster",
            )
        effective_indices = [
            member_idx
            for member_idx, member in enumerate(unit.personnel)
            if member.is_effective()
        ]
        if not effective_indices:
            raise RuntimeError(
                f"casualty_pulse {ev.action_id!r} target unit {unit.entity_id!r} "
                "has no effective personnel remaining",
            )
        morale_runtime = getattr(ctx, "morale_runtime", None)
        if morale_runtime is None:
            raise RuntimeError(
                f"casualty_pulse {ev.action_id!r} requires a MoraleRuntime owner",
            )
        if unit.entity_id not in morale_runtime.records:
            raise ValueError(
                f"casualty_pulse {ev.action_id!r} unit {unit.entity_id!r} "
                "is not registered in MoraleRuntime",
            )

        cal = getattr(ctx, "calibration", None)
        destruction_threshold = float(
            cal.get("destruction_threshold", 0.5) if cal is not None else 0.5,
        )
        disable_threshold = float(
            cal.get("disable_threshold", 0.3) if cal is not None else 0.3,
        )

        # Deterministic selection from the tail of effective personnel (junior crew first).
        applied_count = min(ev.casualties, len(effective_indices))
        selected_indices = list(reversed(effective_indices[-applied_count:]))
        pre_injuries = [(member_idx, unit.personnel[member_idx].injury) for member_idx in selected_indices]
        status_before = unit.status
        speed_before = unit.speed
        total_personnel = len(unit.personnel)
        effective_before = len(effective_indices)
        morale_record_before = morale_runtime.record_for(unit.entity_id)
        morale_before = morale_record_before.current_state
        rout_before = morale_runtime.rout_engine._active_rout_snapshot(unit.entity_id)
        morale_rng_before = copy.deepcopy(morale_runtime.rng.bit_generator.state)

        try:
            affected_member_ids: list[str] = []
            for member_idx in selected_indices:
                member = unit.personnel[member_idx]
                PersonnelManager.apply_casualty(
                    unit.personnel,
                    member.member_id,
                    InjuryState.KIA,
                )
                affected_member_ids.append(member.member_id)

            effective_after = PersonnelManager.effective_count(unit.personnel)
            loss_fraction = (total_personnel - effective_after) / total_personnel
            if effective_after == 0 or loss_fraction >= destruction_threshold:
                next_status = UnitStatus.DESTROYED
            elif loss_fraction >= disable_threshold and status_before is not UnitStatus.DISABLED:
                next_status = UnitStatus.DISABLED
            else:
                next_status = status_before

            if next_status is not status_before:
                unit.status = next_status
                unit.speed = 0.0
                morale_runtime.rout_engine._remove_active_rout(unit.entity_id)

            # Route casualty shock on surviving active/routing units through MoraleRuntime
            # before publishing casualty/damage/status events so a morale-owner failure
            # rolls back atomically without emitting phantom events into the recorder.
            if (
                unit.status in (UnitStatus.ACTIVE, UnitStatus.ROUTING)
                and elapsed_s > 0.0
                and morale_runtime.record_for(unit.entity_id).last_check_time_s != elapsed_s
            ):
                leadership_present = (
                    PersonnelManager.role_effectiveness(unit.personnel, CrewRole.COMMANDER) > 0.0
                )
                cohesion = float(
                    cal.get(f"{unit.side}_cohesion", 0.7) if cal is not None else 0.7,
                )
                active_own = sum(
                    1
                    for u in ctx.units_by_side.get(unit.side, ())
                    if u.status is UnitStatus.ACTIVE
                )
                active_enemy = sum(
                    1
                    for other_side, other_units in ctx.units_by_side.items()
                    if other_side != unit.side
                    for u in other_units
                    if u.status is UnitStatus.ACTIVE
                )
                force_ratio = active_own / active_enemy if active_enemy > 0 else 10.0
                morale_runtime.check_transition(
                    unit.entity_id,
                    loss_fraction,
                    0.0,
                    leadership_present,
                    cohesion,
                    force_ratio,
                    timestamp=timestamp,
                    current_time_s=elapsed_s,
                )

            status_after = unit.status
            morale_after = morale_runtime.record_for(unit.entity_id).current_state

            for member_id in affected_member_ids:
                bus.publish(
                    PersonnelCasualtyEvent(
                        timestamp=timestamp,
                        source=ModuleId.ENTITIES,
                        unit_id=unit.entity_id,
                        member_id=member_id,
                        severity=InjuryState.KIA,
                    ),
                )
            bus.publish(
                DamageEvent(
                    timestamp=timestamp,
                    source=ModuleId.COMBAT,
                    target_id=unit.entity_id,
                    damage_amount=float(len(affected_member_ids)),
                    damage_type="scripted_casualty_pulse",
                    location="personnel",
                ),
            )
            if next_status is not status_before:
                if next_status is UnitStatus.DESTROYED:
                    bus.publish(
                        UnitDestroyedEvent(
                            timestamp=timestamp,
                            source=ModuleId.COMBAT,
                            unit_id=unit.entity_id,
                            cause="scripted_casualty_pulse",
                            side=unit.side,
                            weapon_id="",
                        ),
                    )
                elif next_status is UnitStatus.DISABLED:
                    bus.publish(
                        UnitDisabledEvent(
                            timestamp=timestamp,
                            source=ModuleId.COMBAT,
                            unit_id=unit.entity_id,
                            cause="scripted_casualty_pulse",
                            side=unit.side,
                            weapon_id="",
                        ),
                    )
        except Exception:
            for member_idx, old_injury in pre_injuries:
                unit.personnel[member_idx].injury = old_injury
            unit.status = status_before
            unit.speed = speed_before
            morale_runtime._store._active[unit.entity_id] = morale_record_before
            morale_runtime.rout_engine._restore_active_rout(unit.entity_id, rout_before)
            morale_runtime.rng.bit_generator.state = morale_rng_before
            raise

        return {
            "action_type": "casualty_pulse",
            "unit_id": unit.entity_id,
            "requested_casualties": int(ev.casualties),
            "applied_casualties": len(affected_member_ids),
            "affected_member_ids": affected_member_ids,
            "effective_personnel_before": effective_before,
            "effective_personnel_after": effective_after,
            "total_personnel": total_personnel,
            "status_before": status_before.name,
            "status_after": status_after.name,
            "morale_before": morale_before.name,
            "morale_after": morale_after.name,
        }

    @staticmethod
    def _require_in_terrain_extent(
        ctx: Any,
        action_id: str,
        field_name: str,
        coords: list[float],
    ) -> None:
        heightmap = getattr(ctx, "heightmap", None)
        if heightmap is None:
            return
        min_e, max_e, min_n, max_n = heightmap.extent
        easting, northing = coords[0], coords[1]
        if not (min_e <= easting <= max_e and min_n <= northing <= max_n):
            raise ValueError(
                f"Scripted action {action_id!r} {field_name} "
                f"({easting:g}, {northing:g}) lies outside terrain extent "
                f"[{min_e:g}, {max_e:g}] x [{min_n:g}, {max_n:g}]",
            )

    @staticmethod
    def _is_suspended_in_aggregate(ctx: Any, unit_id: str) -> bool:
        agg_eng = getattr(ctx, "aggregation_engine", None)
        if agg_eng is None:
            return False
        aggregates = getattr(agg_eng, "active_aggregates", None) or {}
        for agg in aggregates.values():
            snapshots = getattr(agg, "snapshots", ())
            if any(
                getattr(snap, "unit_state", {}).get("entity_id") == unit_id
                for snap in snapshots
            ):
                return True
        return False

    def _find_unit(self, ctx: Any, unit_id: str) -> Unit | None:
        if not unit_id:
            return None
        for units in ctx.units_by_side.values():
            for u in units:
                if u.entity_id == unit_id:
                    return u
        return None

    # ── Engagement detection ────────────────────────────────────────

    def detect_engagements(
        self,
        ctx: Any,
        battle_manager: BattleManager,
    ) -> list[BattleContext]:
        """Detect new engagements and reconcile battle topology via the battle manager."""
        return battle_manager.detect_engagement(
            ctx.units_by_side,
            engagement_range_m=self._config.engagement_detection_range_m,
            timestamp=ctx.clock.current_time,
            ctx=ctx,
        )

    # ── State persistence ───────────────────────────────────────────

    def get_state(self) -> dict[str, Any]:
        """Capture campaign manager state."""
        scripted_block: dict[str, Any] = {}
        if self._script_declarations:
            if any(
                rec.disposition is ScriptedActionDisposition.ATTEMPTED
                for rec in self._script_records
            ):
                raise RuntimeError(
                    "Cannot checkpoint an uncommitted in-flight scripted action",
                )
            scripted_block = {
                "scripted_events": {
                    "schedule_sha256": self._schedule_digest,
                    "completed": [
                        rec.ordinal
                        for rec in self._script_records
                        if rec.disposition is ScriptedActionDisposition.COMMITTED
                    ],
                    "actions": [rec.to_state() for rec in self._script_records],
                },
            }
        return {
            **scripted_block,
            "reinforcements": [
                {
                    "arrived": e.arrived,
                    "side": e.config.side,
                    "arrival_time_s": e.config.arrival_time_s,
                    "actual_arrival_time_s": e.actual_arrival_time_s,
                    "wave_ordinal": e.wave_ordinal,
                    "config": e.config.model_dump(mode="json"),
                    **({"legacy_ids": True} if e.legacy_ids else {}),
                }
                for e in self._reinforcements
            ],
        }

    def _stage_state(
        self,
        state: dict[str, Any],
        *,
        allow_legacy: bool = False,
    ) -> list[tuple[ReinforcementEntry, bool, float, bool]]:
        """Validate checkpoint state and return a non-mutating commit plan."""
        raw_reinforcements = state.get("reinforcements", [])
        if not isinstance(raw_reinforcements, list):
            raise ValueError("Checkpoint reinforcements must be a list")
        if len(raw_reinforcements) != len(self._reinforcements):
            raise ValueError(
                "Incompatible reinforcement schedule topology: checkpoint "
                f"has {len(raw_reinforcements)} waves, runtime has "
                f"{len(self._reinforcements)}",
            )

        staged: list[tuple[ReinforcementEntry, bool, float, bool]] = []
        for entry, rdata in zip(
            self._reinforcements,
            raw_reinforcements,
            strict=True,
        ):
            if not isinstance(rdata, dict):
                raise ValueError(
                    "Checkpoint reinforcement entries must be mappings",
                )
            has_ordinal = "wave_ordinal" in rdata
            has_config = "config" in rdata
            if has_ordinal != has_config:
                raise ValueError(
                    "Checkpoint reinforcement topology must contain both "
                    "wave_ordinal and config, or neither for a legacy entry",
                )
            is_legacy_shape = not has_ordinal
            if is_legacy_shape:
                if not allow_legacy:
                    raise ValueError(
                        "Legacy reinforcement checkpoint entries require a "
                        "versionless engine checkpoint",
                    )
                if (
                    rdata.get("side") != entry.config.side
                    or rdata.get("arrival_time_s")
                    != entry.config.arrival_time_s
                ):
                    raise ValueError(
                        "Incompatible legacy reinforcement schedule topology "
                        f"at wave {entry.wave_ordinal}",
                    )
            else:
                raw_ordinal = rdata["wave_ordinal"]
                if (
                    isinstance(raw_ordinal, bool)
                    or not isinstance(raw_ordinal, int)
                    or raw_ordinal != entry.wave_ordinal
                ):
                    raise ValueError(
                        "Incompatible reinforcement schedule topology at wave "
                        f"{entry.wave_ordinal}: checkpoint ordinal is "
                        f"{raw_ordinal!r}",
                    )
                expected_config = entry.config.model_dump(mode="json")
                if not _json_values_equal(rdata["config"], expected_config):
                    raise ValueError(
                        "Incompatible reinforcement schedule topology at wave "
                        f"{entry.wave_ordinal}: configuration differs",
                    )
                if (
                    rdata.get("side") != entry.config.side
                    or not _json_values_equal(
                        rdata.get("arrival_time_s"),
                        entry.config.arrival_time_s,
                    )
                ):
                    raise ValueError(
                        "Incompatible reinforcement schedule topology at wave "
                        f"{entry.wave_ordinal}: side or arrival time differs",
                    )

            legacy_ids = rdata.get("legacy_ids", False)
            if not isinstance(legacy_ids, bool):
                raise ValueError(
                    "Checkpoint reinforcement legacy_ids flag must be boolean "
                    f"at wave {entry.wave_ordinal}",
                )
            if is_legacy_shape:
                if "legacy_ids" in rdata and not legacy_ids:
                    raise ValueError(
                        "Legacy reinforcement checkpoint entries must use "
                        "legacy IDs",
                    )
                legacy_ids = True
            arrived = rdata.get("arrived")
            if not isinstance(arrived, bool):
                raise ValueError(
                    "Checkpoint reinforcement arrived flag must be boolean "
                    f"at wave {entry.wave_ordinal}",
                )
            actual_arrival = rdata.get("actual_arrival_time_s")
            if (
                isinstance(actual_arrival, bool)
                or not isinstance(actual_arrival, (int, float))
                or not math.isfinite(float(actual_arrival))
                or float(actual_arrival) < 0.0
            ):
                raise ValueError(
                    "Checkpoint reinforcement actual_arrival_time_s must be "
                    f"a finite non-negative number at wave {entry.wave_ordinal}",
                )
            staged.append(
                (entry, arrived, float(actual_arrival), legacy_ids),
            )

        return staged

    def validate_checkpoint_roster(
        self,
        state: dict[str, Any],
        context_state: dict[str, Any],
        *,
        allow_legacy: bool = False,
        staged_plan: CampaignStatePlan | None = None,
        checkpoint_elapsed_s: float | None = None,
        checkpoint_tick: int | None = None,
    ) -> None:
        """Cross-check arrival flags against the checkpoint force roster."""
        if staged_plan is None:
            staged = self._stage_state(
                state,
                allow_legacy=allow_legacy,
            )
        else:
            self._validate_plan_binding(staged_plan)
            staged = list(staged_plan.entries)
        staged_script_records: tuple[ScriptedActionRecord, ...] = ()
        if checkpoint_elapsed_s is not None:
            if (
                isinstance(checkpoint_elapsed_s, bool)
                or not isinstance(checkpoint_elapsed_s, (int, float))
                or not math.isfinite(float(checkpoint_elapsed_s))
                or float(checkpoint_elapsed_s) < 0.0
                or isinstance(checkpoint_tick, bool)
                or not isinstance(checkpoint_tick, int)
                or checkpoint_tick < 0
            ):
                raise ValueError(
                    "Checkpoint reinforcement timing requires a finite "
                    "non-negative elapsed time and strict tick",
                )
            elapsed_s = float(checkpoint_elapsed_s)
            if self._script_declarations:
                staged_script_records = (
                    staged_plan.script_records
                    if staged_plan is not None
                    else self._stage_scripts(state)
                )
                for rec in staged_script_records:
                    if checkpoint_tick == 0:
                        if rec.disposition is not ScriptedActionDisposition.PENDING:
                            raise ValueError(
                                "Checkpoint scripted action cannot be executed at tick 0",
                            )
                        continue
                    if rec.due_time_s > elapsed_s:
                        if rec.disposition is not ScriptedActionDisposition.PENDING:
                            raise ValueError(
                                f"Checkpoint scripted action {rec.action_id!r} executed before due_time_s",
                            )
                    else:
                        if rec.disposition is not ScriptedActionDisposition.COMMITTED:
                            raise ValueError(
                                "Checkpoint scripted event completion disagrees with logical time",
                            )
                        assert rec.commit_time_s is not None
                        if rec.commit_time_s > elapsed_s:
                            raise ValueError(
                                f"Checkpoint scripted action {rec.action_id!r} commit_time_s exceeds clock elapsed",
                            )
            for entry, arrived, actual_arrival, _ in staged:
                if arrived and actual_arrival > elapsed_s:
                    raise ValueError(
                        "Checkpoint reinforcement arrived before its sampled "
                        f"time at wave {entry.wave_ordinal}",
                    )
                if (
                    not arrived
                    and checkpoint_tick > 0
                    and actual_arrival <= elapsed_s
                ):
                    raise ValueError(
                        "Checkpoint reinforcement remains pending after its "
                        f"sampled time at wave {entry.wave_ordinal}",
                    )
        elif self._script_declarations:
            staged_script_records = (
                staged_plan.script_records
                if staged_plan is not None
                else self._stage_scripts(state)
            )
        raw_forces = context_state.get("units_by_side")
        if not isinstance(raw_forces, dict):
            raise ValueError(
                "Checkpoint context units_by_side must be a mapping",
            )

        unit_topology: dict[str, tuple[str, str]] = {}
        units_raw_by_id: dict[str, dict[str, Any]] = {}
        for side, raw_units in raw_forces.items():
            if not isinstance(side, str) or not isinstance(raw_units, list):
                raise ValueError(
                    "Checkpoint force sides must map names to unit lists",
                )
            for raw_unit in raw_units:
                if not isinstance(raw_unit, dict):
                    raise ValueError(
                        "Checkpoint force entries must be mappings",
                    )
                entity_id = raw_unit.get("entity_id")
                if not isinstance(entity_id, str):
                    raise ValueError(
                        "Checkpoint force entity_id values must be strings",
                    )
                unit_type = raw_unit.get("unit_type")
                if not isinstance(unit_type, str):
                    raise ValueError(
                        "Checkpoint force unit_type values must be strings",
                    )
                if entity_id in unit_topology:
                    raise ValueError(
                        f"Duplicate checkpoint entity_id {entity_id!r}",
                    )
                unit_topology[entity_id] = (side, unit_type)
                units_raw_by_id[entity_id] = raw_unit

        raw_aggregation = context_state.get("aggregation_engine")
        if raw_aggregation is not None:
            if not isinstance(raw_aggregation, dict):
                raise ValueError(
                    "Checkpoint aggregation_engine must be a mapping",
                )
            raw_aggregates = raw_aggregation.get("aggregates", {})
            if not isinstance(raw_aggregates, dict):
                raise ValueError(
                    "Checkpoint aggregation_engine.aggregates must be a "
                    "mapping",
                )
            for raw_aggregate in raw_aggregates.values():
                if not isinstance(raw_aggregate, dict):
                    raise ValueError(
                        "Checkpoint aggregate entries must be mappings",
                    )
                raw_snapshots = raw_aggregate.get("snapshots", [])
                if not isinstance(raw_snapshots, list):
                    raise ValueError(
                        "Checkpoint aggregate snapshots must be a list",
                    )
                for raw_snapshot in raw_snapshots:
                    if not isinstance(raw_snapshot, dict):
                        raise ValueError(
                            "Checkpoint aggregate snapshots must be mappings",
                        )
                    raw_unit = raw_snapshot.get("unit_state")
                    if not isinstance(raw_unit, dict):
                        raise ValueError(
                            "Checkpoint aggregate unit_state must be a mapping",
                        )
                    entity_id = raw_unit.get("entity_id")
                    unit_type = raw_unit.get("unit_type")
                    side = raw_snapshot.get(
                        "original_side",
                        raw_unit.get("side"),
                    )
                    if not all(
                        isinstance(value, str)
                        for value in (entity_id, unit_type, side)
                    ):
                        raise ValueError(
                            "Checkpoint aggregate constituent identity fields "
                            "must be strings",
                        )
                    if entity_id in unit_topology:
                        raise ValueError(
                            f"Duplicate checkpoint entity_id {entity_id!r}",
                        )
                    unit_topology[entity_id] = (side, unit_type)
                    units_raw_by_id[entity_id] = raw_unit

        if staged_script_records:
            self._validate_script_receipts_against_context(
                staged_script_records,
                context_state=context_state,
                unit_topology=unit_topology,
                units_raw_by_id=units_raw_by_id,
            )

        expected_presence: dict[str, tuple[str, str, bool, int]] = {}
        for entry, arrived, _, legacy_ids in staged:
            for _, entity_id, unit_config in self._reinforcement_unit_specs(
                entry,
                legacy_ids=legacy_ids,
            ):
                prior = expected_presence.get(entity_id)
                must_be_present = arrived or (
                    prior is not None and prior[2]
                )
                expected_presence[entity_id] = (
                    entry.config.side,
                    unit_config.unit_type,
                    must_be_present,
                    entry.wave_ordinal,
                )

        for entity_id, (
            expected_side,
            expected_type,
            must_be_present,
            wave_ordinal,
        ) in expected_presence.items():
            actual_topology = unit_topology.get(entity_id)
            if must_be_present and actual_topology != (
                expected_side,
                expected_type,
            ):
                raise ValueError(
                    "Checkpoint reinforcement arrival flag or unit topology "
                    "disagrees with force roster at wave "
                    f"{wave_ordinal}: {entity_id!r} must be present as "
                    f"{expected_side!r}/{expected_type!r}",
                )
            if not must_be_present and actual_topology is not None:
                raise ValueError(
                    "Checkpoint reinforcement arrival flag disagrees "
                    f"with force roster at wave {wave_ordinal}: "
                    f"{entity_id!r} is present before arrival",
                )

    @staticmethod
    def _validate_script_receipts_against_context(
        records: tuple[ScriptedActionRecord, ...],
        *,
        context_state: dict[str, Any],
        unit_topology: dict[str, tuple[str, str]],
        units_raw_by_id: dict[str, dict[str, Any]],
    ) -> None:
        """Cross-check committed scripted receipts against checkpoint domain state."""
        for rec in records:
            if rec.disposition is not ScriptedActionDisposition.COMMITTED:
                continue
            receipt = rec.effect_receipt
            assert receipt is not None
            if rec.event_type == "hbied_detonation":
                raw_uw = context_state.get("unconventional_engine")
                raw_ieds = raw_uw.get("ieds") if isinstance(raw_uw, dict) else None
                obs_id = receipt["obstacle_id"]
                if (
                    not isinstance(raw_ieds, dict)
                    or not isinstance(raw_ieds.get(obs_id), dict)
                    or raw_ieds[obs_id].get("active") is not False
                ):
                    raise ValueError(
                        f"Checkpoint hbied_detonation receipt {rec.action_id!r} "
                        f"disagrees with unconventional_engine obstacle {obs_id!r}",
                    )
                if receipt["target_unit_id"] not in unit_topology:
                    raise ValueError(
                        f"Checkpoint hbied_detonation receipt {rec.action_id!r} "
                        "references unknown unit",
                    )
            elif rec.event_type == "wp_fire_zone":
                raw_inc = context_state.get("incendiary_engine")
                if not isinstance(raw_inc, dict):
                    raise ValueError(
                        f"Checkpoint wp_fire_zone receipt {rec.action_id!r} "
                        "requires incendiary_engine state",
                    )
                zone_id = receipt["zone_id"]
                known_zones = {
                    z.get("zone_id")
                    for key in ("active_zones", "burned_zones")
                    for z in (raw_inc.get(key) or ())
                    if isinstance(z, dict)
                }
                if zone_id not in known_zones:
                    raise ValueError(
                        f"Checkpoint wp_fire_zone receipt {rec.action_id!r} "
                        f"zone_id {zone_id!r} absent from incendiary_engine",
                    )
            elif rec.event_type == "unit_teleport":
                if receipt["unit_id"] not in unit_topology:
                    raise ValueError(
                        f"Checkpoint unit_teleport receipt {rec.action_id!r} "
                        "references unknown unit",
                    )
            elif rec.event_type == "casualty_pulse":
                raw_unit = units_raw_by_id.get(receipt["unit_id"])
                if raw_unit is None:
                    raise ValueError(
                        f"Checkpoint casualty_pulse receipt {rec.action_id!r} "
                        "references unknown unit",
                    )
                raw_personnel = raw_unit.get("personnel")
                if not isinstance(raw_personnel, list):
                    raise ValueError(
                        f"Checkpoint casualty_pulse unit {receipt['unit_id']!r} "
                        "has invalid personnel state",
                    )
                injury_by_id = {
                    m["member_id"]: m["injury"]
                    for m in raw_personnel
                    if isinstance(m, dict) and "member_id" in m and "injury" in m
                }
                for mid in receipt["affected_member_ids"]:
                    if injury_by_id.get(mid) != int(InjuryState.KIA):
                        raise ValueError(
                            f"Checkpoint casualty_pulse receipt {rec.action_id!r} "
                            f"member {mid!r} is not recorded as KIA in unit state",
                        )

    def _stage_scripts(self, state: dict[str, Any]) -> tuple[ScriptedActionRecord, ...]:
        if not self._script_declarations:
            if "scripted_events" in state:
                raise ValueError("Unexpected scripted event checkpoint without a matching schedule")
            return ()
        raw = state.get("scripted_events")
        if (
            not isinstance(raw, dict)
            or raw.keys() != {"schedule_sha256", "completed", "actions"}
            or raw["schedule_sha256"] != self._schedule_digest
        ):
            raise ValueError("Missing or incompatible scripted event schedule")
        completed = raw["completed"]
        if (
            not isinstance(completed, list)
            or any(type(i) is not int or not 0 <= i < len(self._script_declarations) for i in completed)
            or completed != sorted(set(completed))
        ):
            raise ValueError("Invalid scripted event completion ordinals")
        raw_actions = raw["actions"]
        if not isinstance(raw_actions, list) or len(raw_actions) != len(self._script_declarations):
            raise ValueError("Invalid scripted action records list")

        expected_record_keys = {
            "ordinal",
            "action_id",
            "event_type",
            "due_time_s",
            "disposition",
            "attempt_count",
            "last_attempt_time_s",
            "commit_time_s",
            "effect_receipt",
            "failure_reason",
        }
        staged: list[ScriptedActionRecord] = []
        committed_ordinals: list[int] = []
        for idx, (decl, raw_rec) in enumerate(
            zip(self._script_declarations, raw_actions, strict=True),
        ):
            if not isinstance(raw_rec, dict) or set(raw_rec) != expected_record_keys:
                raise ValueError(f"Invalid scripted action record topology at ordinal {idx}")
            if (
                type(raw_rec["ordinal"]) is not int
                or raw_rec["ordinal"] != idx
                or raw_rec["action_id"] != decl.action_id
                or raw_rec["event_type"] != decl.event_type
                or not _is_finite_number(raw_rec["due_time_s"])
                or float(raw_rec["due_time_s"]) != decl.time_s
            ):
                raise ValueError(f"Scripted action record identity disagrees with schedule at ordinal {idx}")
            raw_disp = raw_rec["disposition"]
            if type(raw_disp) is not str:
                raise ValueError(f"Scripted action disposition must be a string at ordinal {idx}")
            try:
                disposition = ScriptedActionDisposition(raw_disp)
            except ValueError as exc:
                raise ValueError(f"Unknown scripted action disposition {raw_disp!r}") from exc
            if disposition is ScriptedActionDisposition.ATTEMPTED:
                raise ValueError(
                    f"Cannot restore uncommitted in-flight scripted action at ordinal {idx}",
                )
            attempt_count = raw_rec["attempt_count"]
            last_attempt_s = raw_rec["last_attempt_time_s"]
            commit_s = raw_rec["commit_time_s"]
            raw_receipt = raw_rec["effect_receipt"]
            failure_reason = raw_rec["failure_reason"]

            if disposition is ScriptedActionDisposition.PENDING:
                if (
                    attempt_count != 0
                    or type(attempt_count) is not int
                    or last_attempt_s is not None
                    or commit_s is not None
                    or raw_receipt is not None
                    or failure_reason is not None
                ):
                    raise ValueError(f"Invalid pending scripted action record at ordinal {idx}")
                staged.append(
                    ScriptedActionRecord(
                        ordinal=idx,
                        action_id=decl.action_id,
                        event_type=decl.event_type,
                        due_time_s=decl.time_s,
                        disposition=disposition,
                    ),
                )
            elif disposition is ScriptedActionDisposition.COMMITTED:
                if (
                    not _is_strict_pos_int(attempt_count)
                    or not _is_finite_number(last_attempt_s)
                    or not _is_finite_number(commit_s)
                    or float(last_attempt_s) < decl.time_s
                    or float(commit_s) != float(last_attempt_s)
                    or failure_reason is not None
                ):
                    raise ValueError(f"Invalid committed scripted action record at ordinal {idx}")
                validated_receipt = _validate_effect_receipt(
                    decl,
                    raw_receipt,
                    commit_time_s=float(commit_s),
                )
                committed_ordinals.append(idx)
                staged.append(
                    ScriptedActionRecord(
                        ordinal=idx,
                        action_id=decl.action_id,
                        event_type=decl.event_type,
                        due_time_s=decl.time_s,
                        disposition=disposition,
                        attempt_count=attempt_count,
                        last_attempt_time_s=float(last_attempt_s),
                        commit_time_s=float(commit_s),
                        effect_receipt=validated_receipt,
                        failure_reason=None,
                    ),
                )
            elif disposition is ScriptedActionDisposition.FAILED:
                if (
                    not _is_strict_pos_int(attempt_count)
                    or not _is_finite_number(last_attempt_s)
                    or float(last_attempt_s) < decl.time_s
                    or commit_s is not None
                    or raw_receipt is not None
                    or not _is_trimmed_str(failure_reason)
                ):
                    raise ValueError(f"Invalid failed scripted action record at ordinal {idx}")
                staged.append(
                    ScriptedActionRecord(
                        ordinal=idx,
                        action_id=decl.action_id,
                        event_type=decl.event_type,
                        due_time_s=decl.time_s,
                        disposition=disposition,
                        attempt_count=attempt_count,
                        last_attempt_time_s=float(last_attempt_s),
                        commit_time_s=None,
                        effect_receipt=None,
                        failure_reason=failure_reason,
                    ),
                )

        if completed != committed_ordinals:
            raise ValueError(
                "Scripted event completed ordinals disagree with action dispositions",
            )
        return tuple(staged)

    def stage_state(
        self,
        state: dict[str, Any],
        *,
        allow_legacy: bool = False,
    ) -> CampaignStatePlan:
        """Validate state without mutating the reinforcement or scripted schedule."""
        return CampaignStatePlan(
            owner_id=id(self),
            schedule_binding=(self._schedule_bound, self._schedule_digest),
            script_records=self._stage_scripts(state),
            entries=tuple(
                self._stage_state(
                    state,
                    allow_legacy=allow_legacy,
                ),
            ),
        )

    def _validate_plan_binding(self, plan: CampaignStatePlan) -> None:
        if plan.owner_id != id(self):
            raise ValueError(
                "Campaign checkpoint plan belongs to another manager",
            )
        # A standalone manager can bind its first schedule between staging
        # and commit. An older, schedule-free plan cannot rewind that cursor.
        if plan.schedule_binding != (self._schedule_bound, self._schedule_digest):
            raise ValueError("Campaign checkpoint plan no longer matches the scripted schedule")
        if len(plan.entries) != len(self._reinforcements):
            raise ValueError(
                "Campaign checkpoint plan no longer matches the runtime",
            )

    def commit_state(self, plan: CampaignStatePlan) -> None:
        """Commit a validated campaign state plan without reparsing input."""
        self._validate_plan_binding(plan)
        for entry, arrived, actual_arrival, legacy_ids in plan.entries:
            entry.arrived = arrived
            entry.actual_arrival_time_s = actual_arrival
            entry.legacy_ids = legacy_ids
        self._script_records = [
            ScriptedActionRecord(
                ordinal=rec.ordinal,
                action_id=rec.action_id,
                event_type=rec.event_type,
                due_time_s=rec.due_time_s,
                disposition=rec.disposition,
                attempt_count=rec.attempt_count,
                last_attempt_time_s=rec.last_attempt_time_s,
                commit_time_s=rec.commit_time_s,
                effect_receipt=copy.deepcopy(rec.effect_receipt),
                failure_reason=rec.failure_reason,
            )
            for rec in plan.script_records
        ]

    def set_state(
        self,
        state: dict[str, Any],
        *,
        allow_legacy: bool = False,
    ) -> None:
        """Validate and atomically restore campaign manager state."""
        self.commit_state(
            self.stage_state(
                state,
                allow_legacy=allow_legacy,
            ),
        )
