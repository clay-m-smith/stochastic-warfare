"""Campaign-level manager — strategic AI, reinforcements, supply.

Orchestrates strategic-tick logic: reinforcement arrivals, supply
network updates, strategic AI cycles, strategic movement, maintenance,
and engagement detection.  No domain logic — only sequencing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import numpy as np
from pydantic import BaseModel

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.simulation.battle import (
    BattleContext, BattleManager,
    _movement_target, _should_hold_position,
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


@dataclass(frozen=True)
class CampaignStatePlan:
    """Validated, owner-bound campaign checkpoint commit plan."""

    owner_id: int
    schedule_binding: tuple[bool, str | None]
    entries: tuple[tuple[ReinforcementEntry, bool, float, bool], ...]
    completed_scripts: tuple[int, ...]


def _schedule_digest(events: list[ScriptedEventConfig]) -> str:
    if not isinstance(events, list) or any(type(ev) is not ScriptedEventConfig for ev in events):
        raise ValueError("Invalid scripted event declaration")
    # Hash what dispatch actually reads. Model serializers can silently map
    # distinct Python values (e.g. bytes and str) onto the same JSON value.
    declarations = [dict(time_s=ev.time_s, event_type=ev.event_type, params=ev.params) for ev in events]
    try:
        payload = json.dumps(declarations, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid scripted event JSON") from exc
    if not _json_values_equal(declarations, json.loads(payload)):
        raise ValueError("Scripted event values must be JSON-native")
    return hashlib.sha256(payload.encode()).hexdigest()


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
        self._script_times: tuple[float, ...] = ()
        if scripted_events is not None:
            self._bind_schedule(scripted_events)
        self._completed_scripts: set[int] = set()
        self._reinforcements: list[ReinforcementEntry] = []
        self._schedule_signature: list[dict[str, Any]] | None = None

    def _bind_schedule(self, declarations: list[ScriptedEventConfig]) -> None:
        self._schedule_digest = _schedule_digest(declarations) if declarations else None
        self._script_times = tuple(ev.time_s for ev in declarations)
        self._schedule_bound = True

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
        import math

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

        for side in sides:
            if side in defensive:
                for unit in units_by_side[side]:
                    _observe(
                        unit,
                        (
                            MovementReason.DEFENSIVE_HOLD
                            if unit.status == UnitStatus.ACTIVE
                            else MovementReason.INACTIVE
                        ),
                        unit.position,
                    )
                continue

            active_own = [u for u in units_by_side[side]
                          if u.status == UnitStatus.ACTIVE]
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
                        u for u in units_by_side[other_side]
                        if u.status == UnitStatus.ACTIVE
                    )
            if not enemies:
                for unit in units_by_side[side]:
                    _observe(
                        unit,
                        (
                            MovementReason.NO_TARGET
                            if unit.status == UnitStatus.ACTIVE
                            else MovementReason.INACTIVE
                        ),
                        unit.position,
                    )
                continue

            for unit in units_by_side[side]:
                if unit.status != UnitStatus.ACTIVE:
                    _observe(
                        unit,
                        MovementReason.INACTIVE,
                        unit.position,
                    )
            for u in active_own:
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
                tx, ty = _movement_target(u.position, enemies)
                dx = tx - u.position.easting
                dy = ty - u.position.northing
                dist = math.sqrt(dx * dx + dy * dy)
                if dist < 1.0:
                    _observe(u, MovementReason.NO_TARGET, pre_position)
                    continue

                # Perpendicular offset to maintain formation spacing
                if len(active_own) > 1:
                    own_cx = sum(ou.position.easting for ou in active_own) / len(active_own)
                    own_cy = sum(ou.position.northing for ou in active_own) / len(active_own)
                    lat_dx = u.position.easting - own_cx
                    lat_dy = u.position.northing - own_cy
                    perp_x, perp_y = -dy / dist, dx / dist
                    lat_proj = lat_dx * perp_x + lat_dy * perp_y
                    tx += perp_x * lat_proj
                    ty += perp_y * lat_proj
                    dx = tx - u.position.easting
                    dy = ty - u.position.northing
                    dist = math.sqrt(dx * dx + dy * dy)
                    if dist < 1.0:
                        _observe(u, MovementReason.NO_TARGET, pre_position)
                        continue

                move_dist = min(effective_speed * dt, dist)
                scale = move_dist / dist
                new_e = u.position.easting + dx * scale
                new_n = u.position.northing + dy * scale
                object.__setattr__(
                    u, "position",
                    Position(easting=new_e, northing=new_n,
                             altitude=u.position.altitude),
                )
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

    # ── Scripted events (Phase 101) ─────────────────────────────────

    def validate_scripted_events(self, ctx: Any) -> None:
        """Pin both the declared and dispatched schedule, including order."""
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

    def check_scripted_events(
        self,
        ctx: Any,
        elapsed_s: float,
        *,
        failure_handler: RuntimeFailureHandler | None = None,
    ) -> int:
        """Fire scripted events whose time has elapsed (Phase 101).

        Generic schedules use manager-owned declaration ordinals; time order
        need not match declaration order. Returns the number fired this call.
        Failed dispatches propagate unless ``failure_handler`` records and
        explicitly suppresses them.

        Honest semantics: each handler invokes real engine APIs
        (IED detonation, fire-zone creation, unit teleport, casualty
        application). No magic kills or forced victory.
        """
        events = getattr(ctx, "scripted_events", None)
        if events is None and not self._schedule_bound:
            return 0
        self.validate_scripted_events(ctx)
        fired_set = self._completed_scripts
        fired_count = 0
        for idx, ev in enumerate(events):
            if idx in fired_set:
                continue
            if elapsed_s < ev.time_s:
                continue
            try:
                self._dispatch_scripted_event(ctx, ev, idx)
                fired_set.add(idx)
                fired_count += 1
                logger.info(
                    "Scripted event fired: idx=%d type=%s t=%.0fs",
                    idx, ev.event_type, elapsed_s,
                )
            except Exception as exc:
                if failure_handler is None or not failure_handler(
                    "simulation.campaign",
                    "dispatch_scripted_event",
                    exc,
                ):
                    raise
                fired_set.add(idx)  # don't retry failed events
        return fired_count

    def _dispatch_scripted_event(
        self,
        ctx: Any,
        ev: Any,  # ScriptedEventConfig
        idx: int,
    ) -> None:
        """Dispatch one scripted event to its handler."""
        etype = ev.event_type
        params = ev.params or {}
        clock = getattr(ctx, "clock", None)
        ts = clock.current_time if clock is not None else datetime.min

        if etype == "hbied_detonation":
            uw_eng = getattr(ctx, "unconventional_engine", None)
            if uw_eng is None:
                return
            obstacle_id = params.get("obstacle_id")
            # Support index-based lookup: obstacle_index -> initial_ied_obstacle_ids[i]
            if obstacle_id is None:
                oi = params.get("obstacle_index")
                ids = getattr(ctx, "initial_ied_obstacle_ids", [])
                if oi is not None and 0 <= oi < len(ids):
                    obstacle_id = ids[oi]
            target_unit_id = params.get("target_unit_id", "")
            if obstacle_id:
                uw_eng.detonate_ied(obstacle_id, target_unit_id, timestamp=ts)

        elif etype == "wp_fire_zone":
            inc_eng = getattr(ctx, "incendiary_engine", None)
            if inc_eng is None:
                return
            center = params.get("center", [0.0, 0.0])
            radius_m = float(params.get("radius_m", 50.0))
            fuel_load = float(params.get("fuel_load", 0.6))
            duration_s = float(params.get("duration_s", 1800.0))
            pos = Position(float(center[0]), float(center[1]), 0.0)
            _weather = getattr(ctx, "weather_engine", None)
            _ws, _wd = 0.0, 0.0
            if _weather is not None:
                try:
                    _ws = _weather.current.wind.speed
                    _wd = _weather.current.wind.direction
                except AttributeError:
                    pass
            inc_eng.create_fire_zone(
                position=pos,
                radius_m=radius_m,
                fuel_load=fuel_load,
                wind_speed_mps=_ws,
                wind_dir_rad=_wd,
                duration_s=duration_s,
                timestamp=ctx.clock.elapsed.total_seconds(),
            )

        elif etype == "unit_teleport":
            unit_id = params.get("unit_id", "")
            target = params.get("position", [0.0, 0.0])
            unit = self._find_unit(ctx, unit_id)
            if unit is None:
                return
            new_pos = Position(float(target[0]), float(target[1]), unit.position.altitude)
            object.__setattr__(unit, "position", new_pos)

        elif etype == "casualty_pulse":
            unit_id = params.get("unit_id", "")
            casualties = int(params.get("casualties", 1))
            unit = self._find_unit(ctx, unit_id)
            if unit is None or not unit.personnel:
                return
            # Remove up to N personnel from the back of the roster
            for _ in range(min(casualties, len(unit.personnel))):
                try:
                    unit.personnel.pop()
                except IndexError:
                    break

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
        """Detect new engagements using the battle manager."""
        return battle_manager.detect_engagement(
            ctx.units_by_side,
            engagement_range_m=self._config.engagement_detection_range_m,
            timestamp=ctx.clock.current_time,
        )

    # ── State persistence ───────────────────────────────────────────

    def get_state(self) -> dict[str, Any]:
        """Capture campaign manager state."""
        return {
            **(
                {
                    "scripted_events": {
                        "schedule_sha256": self._schedule_digest,
                        "completed": sorted(self._completed_scripts),
                    }
                }
                if self._script_times
                else {}
            ),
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
            if self._script_times:
                completed = staged_plan.completed_scripts if staged_plan else self._stage_scripts(state)
                due_scripts = tuple(
                    i for i, due_s in enumerate(self._script_times) if checkpoint_tick and due_s <= elapsed_s
                )
                if completed != due_scripts:
                    raise ValueError("Checkpoint scripted event completion disagrees with logical time")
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
        raw_forces = context_state.get("units_by_side")
        if not isinstance(raw_forces, dict):
            raise ValueError(
                "Checkpoint context units_by_side must be a mapping",
            )

        unit_topology: dict[str, tuple[str, str]] = {}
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

    def _stage_scripts(self, state: dict[str, Any]) -> tuple[int, ...]:
        if not self._script_times:
            if "scripted_events" in state:
                raise ValueError("Unexpected scripted event checkpoint without a matching schedule")
            return ()
        raw = state.get("scripted_events")
        if (
            not isinstance(raw, dict)
            or raw.keys() != {"schedule_sha256", "completed"}
            or raw["schedule_sha256"] != self._schedule_digest
        ):
            raise ValueError("Missing or incompatible scripted event schedule")
        completed = raw["completed"]
        if (
            not isinstance(completed, list)
            or any(type(i) is not int or not 0 <= i < len(self._script_times) for i in completed)
            or completed != sorted(set(completed))
        ):
            raise ValueError("Invalid scripted event completion ordinals")
        return tuple(completed)

    def stage_state(
        self,
        state: dict[str, Any],
        *,
        allow_legacy: bool = False,
    ) -> CampaignStatePlan:
        """Validate state without mutating the reinforcement schedule."""
        return CampaignStatePlan(
            owner_id=id(self),
            schedule_binding=(self._schedule_bound, self._schedule_digest),
            completed_scripts=self._stage_scripts(state),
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
        self._completed_scripts = set(plan.completed_scripts)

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
