"""Master simulation engine — top-level orchestrator for campaign runs.

Ties all domain modules together into a coherent multi-scale simulation
loop.  Manages tick resolution switching (strategic ↔ operational ↔
tactical), delegates to :class:`CampaignManager` and :class:`BattleManager`
for scale-specific logic, and coordinates victory evaluation, event
recording, and checkpointing.

No domain logic lives here — only sequencing, resolution management,
and state collection.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, IntEnum
from types import MappingProxyType
from typing import Any

import numpy as np
from pydantic import BaseModel
from scipy.spatial import cKDTree

from stochastic_warfare.c2.orders.air_orders import AircraftAvailability
from stochastic_warfare.c2.planning.process import PlanningPhase
from stochastic_warfare.core.checkpoint import NumpyEncoder, decode_checkpoint_json
from stochastic_warfare.core.logging import get_logger
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.detection.detection import (
    BattleScanPruneScope,
    DetectionEngine,
)
from stochastic_warfare.detection.fog_of_war import (
    FogOfWarManager,
    FogOfWarScanPrunePlan,
)
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.battle import BattleConfig, BattleContext, BattleManager
from stochastic_warfare.simulation.campaign import CampaignConfig, CampaignManager
from stochastic_warfare.simulation.catalog_identity import resolved_catalog_revision
from stochastic_warfare.simulation.movement_diagnostics import MovementStage
from stochastic_warfare.simulation.performance_flags import (
    PerformanceExecutionReceipt,
    resolve_cross_bound_runtime_performance_flags,
    resolve_supported_runtime_performance_flags,
)
from stochastic_warfare.simulation.recorder import SimulationRecorder
from stochastic_warfare.simulation.scenario import SimulationContext
from stochastic_warfare.simulation.tactical_targeting import (
    TacticalTargetingRuntime,
    TargetingInterval,
    targeting_checkpoint_interval_from_state,
    targeting_visibility_bound_m,
)
from stochastic_warfare.simulation.terminal import TerminalOutcome, classify_terminal, terminal_summary
from stochastic_warfare.simulation.victory import VictoryEvaluator, VictoryResult

logger = get_logger(__name__)

_CHECKPOINT_VERSION = 120
PRODUCTION_TERMINAL_CONDITION_TYPES: frozenset[str] = frozenset(
    {
        "armistice",
        "attrition_ratio",
        "ceasefire",
        "force_destroyed",
        "max_ticks",
        "morale_collapsed",
        "supply_exhausted",
        "territory_control",
        "time_expired",
    },
)


def _validate_performance_checkpoint_integrity(
    *,
    context_state: dict[str, Any],
    performance_receipt: PerformanceExecutionReceipt | dict[str, Any],
    fog_of_war_enabled: bool,
) -> None:
    """Reconcile the three Phase 118 checkpoint evidence owners.

    The battle receipt, FOW cadence scheduler, and indexed-RNG transcript are
    independently persisted owners.  A valid checkpoint must describe one
    common committed interval history before capture or restore may proceed.
    """
    if type(fog_of_war_enabled) is not bool:
        raise ValueError("fog_of_war_enabled must be a strict boolean")
    receipt = (
        performance_receipt
        if type(performance_receipt) is PerformanceExecutionReceipt
        else PerformanceExecutionReceipt.from_state(performance_receipt)
    )
    resolve_supported_runtime_performance_flags(receipt.effective_flags)
    try:
        fog_state = context_state.get("fog_of_war")
        if fog_state is None:
            if fog_of_war_enabled:
                raise KeyError("fog_of_war")
            # Lightweight or explicitly FOW-free runtimes have no cadence
            # authority.  Their only valid topology is the zero-work disabled
            # branch below; use the receipt's completeness solely so absence
            # is not mistaken for contradictory evidence.
            cadence = {
                "complete_from_tick_zero": receipt.complete_from_tick_zero,
                "committed_ordinal": 0,
            }
        else:
            cadence = fog_state["cadence"]
        indexed = context_state["rng"]["indexed_fow"]
        transcript = indexed["transcript"]
    except (KeyError, TypeError) as exc:
        raise ValueError(
            "Phase 118 checkpoint evidence owners are missing or malformed",
        ) from exc
    if not all(type(value) is dict for value in (cadence, indexed, transcript)):
        raise ValueError(
            "Phase 118 checkpoint evidence owners must be mappings",
        )

    cadence_complete = cadence.get("complete_from_tick_zero")
    indexed_complete = indexed.get("complete_from_tick_zero")
    if type(cadence_complete) is not bool or type(indexed_complete) is not bool:
        raise ValueError(
            "Phase 118 checkpoint completeness fields must be booleans",
        )
    if not (receipt.complete_from_tick_zero == cadence_complete == indexed_complete):
        raise ValueError(
            "Performance receipt, cadence, and indexed-RNG completeness evidence disagree",
        )

    cadence_intervals = cadence.get("committed_ordinal")
    indexed_intervals = transcript.get("committed_interval_count")
    indexed_entries = transcript.get("committed_entry_count")
    if any(
        type(value) is not int or value < 0
        for value in (
            cadence_intervals,
            indexed_intervals,
            indexed_entries,
        )
    ):
        raise ValueError(
            "Phase 118 checkpoint evidence counters must be non-negative strict integers",
        )

    if fog_of_war_enabled:
        if not (cadence_intervals == receipt.tactical_intervals == indexed_intervals):
            raise ValueError(
                "Enabled FOW checkpoint cadence, receipt, and indexed-RNG interval counts disagree",
            )
        indexed_receipt = receipt.fow.indexed_rng
        if not (
            indexed_entries
            == indexed_receipt.blocks
            == indexed_receipt.detection_lanes
            == indexed_receipt.transcript_entries
        ):
            raise ValueError(
                "Enabled FOW checkpoint indexed-entry and receipt counts disagree",
            )
        return

    if any(
        (
            cadence_intervals,
            indexed_intervals,
            indexed_entries,
            receipt.fow.side_cycles,
            receipt.fow.indexed_rng.blocks,
        ),
    ):
        raise ValueError(
            "Disabled FOW checkpoint contains cadence, side-cycle, or indexed-RNG work",
        )


def _checkpoint_targeting_memberships(
    interval: TargetingInterval | None,
    *,
    battle_plan: Any,
    checkpoint_tick: int,
    checkpoint_elapsed_s: float,
) -> tuple[dict[str, tuple[str, ...]] | None, bool]:
    """Cross-check persisted targeting battles against staged battle state."""
    active_ids = {
        battle_id
        for battle_id, battle in battle_plan.battles.items()
        if battle.active
    }
    if interval is None:
        return None, False
    if (interval.engine_tick == checkpoint_tick) != (
        interval.logical_time_s == checkpoint_elapsed_s
    ):
        raise ValueError(
            "Checkpoint targeting tick/time disagree with the checkpoint clock",
        )
    interval_is_current = (
        interval.engine_tick == checkpoint_tick
        and interval.logical_time_s == checkpoint_elapsed_s
    )
    memberships = dict(interval.battle_memberships)
    for battle_id, unit_ids in memberships.items():
        battle = battle_plan.battles.get(battle_id)
        if battle is None or set(unit_ids) != set(battle.unit_ids):
            raise ValueError(
                "Checkpoint targeting membership disagrees with staged "
                f"battle {battle_id!r}",
            )
    if interval_is_current and not active_ids <= set(memberships):
        raise ValueError(
            "Checkpoint targeting state omits active battles: "
            f"{sorted(active_ids - set(memberships))!r}",
        )
    return memberships, interval_is_current


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class EngineConfig(BaseModel):
    """Tuning parameters for the simulation engine."""

    checkpoint_interval_ticks: int = 0
    """Ticks between automatic checkpoints.  0 disables auto-checkpoint."""

    max_ticks: int = 1_000_000
    """Safety limit — stop the simulation after this many ticks."""

    snapshot_interval_ticks: int = 100
    """Ticks between recorder state snapshots."""

    enable_selective_los_invalidation: bool = False
    """Use selective cell invalidation instead of full LOS cache clear."""

    resolution_closing_range_mult: float = 2.0
    """Phase 55a: Multiplier on engagement detection range.  When opposing
    forces are within ``engagement_range * mult``, the engine stays at
    OPERATIONAL resolution to prevent overshooting at STRATEGIC ticks."""


# ---------------------------------------------------------------------------
# Tick resolution
# ---------------------------------------------------------------------------


class TickResolution(IntEnum):
    """Time-scale resolution for the simulation loop."""

    STRATEGIC = 0    # 3600s default
    OPERATIONAL = 1  # 300s default
    TACTICAL = 2     # 5s default


class RuntimeExecutionMode(str, Enum):
    """Failure policy for production subsystem execution."""

    STRICT = "strict"
    DEGRADED = "degraded"


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SuppressedRuntimeFailure:
    """Deterministic evidence for one failure suppressed in degraded mode."""

    sequence: int
    tick: int
    logical_time_s: float
    subsystem: str
    operation: str
    exception_type: str
    message: str


@dataclass(frozen=True)
class SimulationRunResult:
    """Outcome of a complete simulation run."""

    ticks_executed: int
    duration_s: float
    victory_result: VictoryResult
    campaign_summary: Any = None  # CampaignSummary or None
    execution_mode: RuntimeExecutionMode = RuntimeExecutionMode.STRICT
    suppressed_failures: tuple[SuppressedRuntimeFailure, ...] = ()

    @property
    def outcome(self) -> TerminalOutcome:
        """Interpret the raw receipt without confusing a cutoff leader with a winner."""
        result = self.victory_result
        if not result.game_over:
            raise ValueError("Incomplete run has no terminal outcome")
        return classify_terminal(result.condition_type, result.winning_side)

    def victory_summary(self) -> dict[str, Any]:
        return terminal_summary(self.victory_result)

    @property
    def authoritative(self) -> bool:
        """Whether the run is eligible for authoritative acceptance use."""
        return (
            self.execution_mode is RuntimeExecutionMode.STRICT
            and not self.suppressed_failures
        )


def _resolve_execution_mode(
    *,
    strict_mode: bool | None,
    execution_mode: RuntimeExecutionMode | None,
) -> RuntimeExecutionMode:
    """Resolve the typed policy while retaining the legacy boolean keyword."""
    if (
        execution_mode is not None
        and type(execution_mode) is not RuntimeExecutionMode
    ):
        raise TypeError("execution_mode must be a RuntimeExecutionMode")
    if strict_mode is None:
        return execution_mode or RuntimeExecutionMode.STRICT
    if type(strict_mode) is not bool:
        raise TypeError("strict_mode must be a strict boolean when provided")
    legacy_mode = (
        RuntimeExecutionMode.STRICT
        if strict_mode
        else RuntimeExecutionMode.DEGRADED
    )
    if execution_mode is not None and execution_mode is not legacy_mode:
        raise ValueError("strict_mode and execution_mode disagree")
    return legacy_mode


# ---------------------------------------------------------------------------
# Master engine
# ---------------------------------------------------------------------------


class SimulationEngine:
    """Top-level simulation orchestrator.

    Manages the master tick loop that ties campaign-level strategy to
    tactical-level battle resolution.  Automatically switches tick
    resolution based on battle state.

    Parameters
    ----------
    ctx : SimulationContext
        Fully-wired context from :class:`ScenarioLoader`.
    config : EngineConfig | None
        Engine tuning parameters.
    campaign_config : CampaignConfig | None
        Campaign manager tuning parameters.
    battle_config : BattleConfig | None
        Battle manager tuning parameters.
    victory_evaluator : VictoryEvaluator | None
        Victory condition evaluator.  If *None*, no victory checks.
    recorder : SimulationRecorder | None
        Event recorder.  If *None*, no event recording.
    """

    def __init__(
        self,
        ctx: SimulationContext,
        config: EngineConfig | None = None,
        campaign_config: CampaignConfig | None = None,
        battle_config: BattleConfig | None = None,
        victory_evaluator: VictoryEvaluator | None = None,
        recorder: SimulationRecorder | None = None,
        strict_mode: bool | None = None,
        *,
        execution_mode: RuntimeExecutionMode | None = None,
    ) -> None:
        resolved_execution_mode = _resolve_execution_mode(
            strict_mode=strict_mode,
            execution_mode=execution_mode,
        )
        effective_performance_flags = resolve_cross_bound_runtime_performance_flags(
            authored_configuration=ctx.config.calibration_overrides,
            typed_calibration=ctx.calibration,
            flat_calibration=(ctx.cal_flat if ctx.cal_flat else ctx.calibration),
        )
        self._ctx = ctx
        self._catalog_revision = resolved_catalog_revision(ctx)
        self._config = config or EngineConfig()
        self._strict_mode = (
            resolved_execution_mode is RuntimeExecutionMode.STRICT
        )
        self._suppressed_failures: list[SuppressedRuntimeFailure] = []
        self._fatal_runtime_failure: BaseException | None = None
        self._targeting_runtime_owner = ctx.tactical_targeting
        if not isinstance(
            self._targeting_runtime_owner,
            TacticalTargetingRuntime,
        ):
            raise RuntimeError(
                "A simulation engine runtime requires tactical-targeting "
                "ownership, including for an empty roster",
            )

        # Sub-managers
        core_rng = ctx.rng_manager.get_stream(
            __import__(
                "stochastic_warfare.core.types", fromlist=["ModuleId"]
            ).ModuleId.CORE
        )
        self._campaign = CampaignManager(
            ctx.event_bus,
            core_rng,
            campaign_config,
            movement_diagnostics=ctx.movement_diagnostics,
            scripted_events=ctx.config.scripted_events,
        )
        self._campaign.set_reinforcements(
            getattr(ctx.config, "reinforcements", []),
        )
        era_contract = ctx.era_runtime_contract
        if era_contract is None:
            raise RuntimeError("SimulationContext lacks EraRuntimeContract")
        self._battle = BattleManager(
            ctx.event_bus,
            battle_config,
            movement_diagnostics=ctx.movement_diagnostics,
            effective_performance_flags=effective_performance_flags,
            tactical_interval_seconds=era_contract.tactical_s,
            failure_handler=self._suppress_runtime_failure,
        )
        self._targeting_default_visibility_m = targeting_visibility_bound_m(
            calibration={},
            default_visibility_m=self._battle._config.default_visibility_m,
            weather_visibility_m=None,
        )
        ctx.targeting_default_visibility_m = (
            self._targeting_default_visibility_m
        )
        self._victory = victory_evaluator
        if recorder is not None and not isinstance(
            recorder,
            SimulationRecorder,
        ):
            raise TypeError("recorder must be a SimulationRecorder")
        self._recorder = recorder
        self._bind_runtime_failure_policies()

        # Tick resolution state
        self._resolution = TickResolution.STRATEGIC
        self._tick_durations = MappingProxyType({
            TickResolution.STRATEGIC: era_contract.strategic_s,
            TickResolution.OPERATIONAL: era_contract.operational_s,
            TickResolution.TACTICAL: era_contract.tactical_s,
        })

        # Detect initial engagement proximity — if opposing forces are
        # already within engagement range at start, begin at tactical
        # resolution instead of strategic (prevents overshooting short
        # engagement scenarios with hour-long ticks).
        initial_battles = self._campaign.detect_engagements(ctx, self._battle)
        if initial_battles:
            logger.info(
                "Forces in contact at start — beginning at TACTICAL resolution"
            )
        self._update_resolution()

        # Set initial tick duration
        ctx.clock.set_tick_duration(
            timedelta(seconds=self._tick_durations[self._resolution])
        )

        # Campaign duration limit
        self._max_duration_s = ctx.config.duration_hours * 3600.0

        # Checkpoints
        self._checkpoints: list[dict[str, Any]] = []

        # Phase 72c: proper init for checkpoint (replaces hasattr guard)
        self._last_ato_day: int = -1
        self._last_victory = VictoryResult(game_over=False)

        # Phase 63b: subscribe to logistics events if enabled
        self._register_event_handlers()
        self._validate_runtime_bindings()

    # ── Properties ────────────────────────────────────────────────────

    @property
    def resolution(self) -> TickResolution:
        """Current tick resolution."""
        return self._resolution

    @property
    def campaign_manager(self) -> CampaignManager:
        """The campaign manager sub-component."""
        return self._campaign

    @property
    def battle_manager(self) -> BattleManager:
        """The battle manager sub-component."""
        return self._battle

    @property
    def victory_evaluator(self) -> VictoryEvaluator | None:
        """The victory evaluator, if any."""
        return self._victory

    @property
    def recorder(self) -> SimulationRecorder | None:
        """The event recorder, if any."""
        return self._recorder

    @property
    def execution_mode(self) -> RuntimeExecutionMode:
        """Return the typed subsystem-failure policy."""
        return (
            RuntimeExecutionMode.STRICT
            if self._strict_mode
            else RuntimeExecutionMode.DEGRADED
        )

    @property
    def strict_mode(self) -> bool:
        """Whether enabled subsystem failures propagate immediately."""
        return self._strict_mode

    @property
    def suppressed_failures(self) -> tuple[SuppressedRuntimeFailure, ...]:
        """Return immutable degraded-mode failure evidence in occurrence order."""
        return tuple(getattr(self, "_suppressed_failures", ()))

    def _suppress_runtime_failure(
        self,
        subsystem: str,
        operation: str,
        exception: Exception,
    ) -> bool:
        """Record a degraded failure, or tell the caller to re-raise it."""
        if self._strict_mode:
            self._latch_runtime_failure(exception)
            return False
        failures = getattr(self, "_suppressed_failures", None)
        if failures is None:
            # Compatibility for lightweight test/tool fixtures that bind the
            # engine methods without invoking the production constructor.
            failures = []
            self._suppressed_failures = failures
        failure = SuppressedRuntimeFailure(
            sequence=len(failures),
            tick=self._ctx.clock.tick_count,
            logical_time_s=self._ctx.clock.elapsed.total_seconds(),
            subsystem=subsystem,
            operation=operation,
            exception_type=(
                f"{type(exception).__module__}.{type(exception).__qualname__}"
            ),
            message=str(exception),
        )
        failures.append(failure)
        logger.error(
            "Suppressed %s.%s failure in degraded mode: %s",
            subsystem,
            operation,
            failure.exception_type,
            exc_info=(
                type(exception),
                exception,
                exception.__traceback__,
            ),
        )
        return True

    def _latch_runtime_failure(self, failure: BaseException) -> None:
        """Preserve the first root failure for every later evidence gate."""
        if self._fatal_runtime_failure is None:
            self._fatal_runtime_failure = failure

    def _raise_if_runtime_failed(self) -> None:
        """Prevent a strict subsystem failure from publishing success."""
        failure = getattr(self, "_fatal_runtime_failure", None)
        if failure is not None:
            raise failure

    def _bind_runtime_failure_policies(self) -> None:
        """Bind enabled nested owners to this engine's failure policy."""
        owners: list[tuple[str, Any]] = []
        for attribute_name in (
            "comms_engine",
            "indirect_fire_engine",
            "space_engine",
        ):
            owner = getattr(self._ctx, attribute_name, None)
            owners.append((attribute_name, owner))
            if owner is None:
                continue
            bind = getattr(owner, "bind_runtime_failure_handler", None)
            if callable(bind):
                bind(self._suppress_runtime_failure)
        self._runtime_failure_policy_owners = tuple(owners)
        if self._recorder is not None:
            self._recorder.bind_runtime_failure_handler(
                self._suppress_runtime_failure,
                event_bus=self._ctx.event_bus,
            )

    def _validate_runtime_failure_policies(self) -> None:
        """Reject nested-owner or recorder policy drift before evidence work."""
        for attribute_name, owner in getattr(
            self,
            "_runtime_failure_policy_owners",
            (),
        ):
            if getattr(self._ctx, attribute_name, None) is not owner:
                raise RuntimeError(
                    f"SimulationContext {attribute_name} owner changed after "
                    "engine construction",
                )
            if owner is None:
                continue
            validate = getattr(
                owner,
                "validate_runtime_failure_handler",
                None,
            )
            if callable(validate):
                validate(self._suppress_runtime_failure)
        if self._recorder is not None:
            self._recorder.validate_runtime_integrity(
                self._suppress_runtime_failure,
                event_bus=self._ctx.event_bus,
            )

    def performance_execution_receipt(self) -> PerformanceExecutionReceipt:
        """Return committed evidence after revalidating every runtime owner."""
        # The tactical receipt owner gets first refusal so its bounded poison
        # diagnostic is not masked by the engine's broader failure latch. A
        # partially restored clock must not obscure the original writer error.
        receipt = self._battle.performance_execution_receipt()
        self._raise_if_runtime_failed()
        self._validate_runtime_bindings()
        return receipt

    def assert_evidence_healthy(self) -> None:
        """Reject evidence exposure after binding, receipt, catalog, or runtime failure."""
        self.performance_execution_receipt()
        self._check_live_catalog()

    def _validate_runtime_bindings(self) -> None:
        """Reject owner, cadence, or domain-config drift before all work."""
        self._validate_runtime_failure_policies()
        if isinstance(self._ctx, SimulationContext):
            self._campaign.validate_scripted_events(self._ctx)
        self._ctx.validate_era_runtime_bindings()
        self._validate_clock_resolution_binding()
        if self._ctx.tactical_targeting is not self._targeting_runtime_owner:
            raise RuntimeError(
                "SimulationContext tactical-targeting owner changed after "
                "engine construction",
            )
        self._battle.validate_performance_runtime(self._ctx)
        # The owner object alone is insufficient: its registered unit/side
        # topology is behavior-affecting mutable state.  Validate the bounded
        # registration before a step can advance the clock or consume RNG.
        self._ctx._validate_targeting_registration()
        try:
            context_default = targeting_visibility_bound_m(
                calibration={},
                default_visibility_m=(
                    self._ctx.targeting_default_visibility_m
                ),
                weather_visibility_m=None,
            )
            battle_default = targeting_visibility_bound_m(
                calibration={},
                default_visibility_m=self._battle._config.default_visibility_m,
                weather_visibility_m=None,
            )
        except ValueError as exc:
            raise RuntimeError(
                "Targeting default visibility binding became invalid",
            ) from exc
        if (
            context_default != self._targeting_default_visibility_m
            or battle_default != self._targeting_default_visibility_m
        ):
            raise RuntimeError(
                "Targeting default visibility binding changed after engine "
                "construction",
            )

    def _validate_clock_resolution_binding(self) -> None:
        """Require the live clock to match the engine's bound resolution."""
        expected_duration = self._tick_durations[self._resolution]
        actual_duration = self._ctx.clock.tick_duration.total_seconds()
        if actual_duration != expected_duration:
            raise RuntimeError(
                "Simulation clock duration diverges from the current "
                "EraRuntimeContract resolution: "
                f"{self._resolution.name} requires {expected_duration}s, "
                f"got {actual_duration}s",
            )

    # ── Phase 63b: event feedback ────────────────────────────────────

    def _register_event_handlers(self) -> None:
        """Subscribe to logistics events when enable_event_feedback is set."""
        cal = getattr(self._ctx, "calibration", None)
        if cal is not None and cal.get("enable_event_feedback", False):
            bus = self._ctx.event_bus
            from stochastic_warfare.logistics.events import (
                ReturnToDutyEvent,
                EquipmentBreakdownEvent,
                MaintenanceCompletedEvent,
            )
            bus.subscribe(ReturnToDutyEvent, self._handle_return_to_duty)
            bus.subscribe(EquipmentBreakdownEvent, self._handle_equipment_breakdown)
            bus.subscribe(MaintenanceCompletedEvent, self._handle_maintenance_completed)

        # Phase 65a: early warning — subscribe to missile launches
        if cal is not None and cal.get("enable_space_effects", False):
            space = getattr(self._ctx, "space_engine", None)
            if space is not None and getattr(space, "early_warning_engine", None) is not None:
                from stochastic_warfare.combat.events import MissileLaunchEvent
                self._ctx.event_bus.subscribe(
                    MissileLaunchEvent, self._handle_missile_launch,
                )

    def _find_unit_by_id(self, unit_id: str) -> Any:
        """Find a unit across all sides by entity_id."""
        for units in self._ctx.units_by_side.values():
            for u in units:
                if u.entity_id == unit_id:
                    return u
        return None

    def _handle_return_to_duty(self, event: Any) -> None:
        """Restore crew member after medical RTD (idempotent; skips destroyed units)."""
        unit = self._find_unit_by_id(event.unit_id)
        if unit is None or getattr(unit, "status", None) == UnitStatus.DESTROYED:
            return
        if not hasattr(unit, "restore_crew_member"):
            return
        med_eng = getattr(self._ctx, "medical_engine", None)
        if med_eng is not None and getattr(med_eng, "runtime_owned", False):
            from stochastic_warfare.entities.personnel import InjuryState

            try:
                record = med_eng.get_casualty(event.member_id, unit_id=event.unit_id)
            except KeyError:
                record = None
            target_state = (
                InjuryState.HEALTHY
                if record is not None and record.severity <= int(InjuryState.MINOR_WOUND)
                else InjuryState.MINOR_WOUND
            )
            for member in getattr(unit, "personnel", ()):
                if member.member_id == event.member_id:
                    if member.injury == target_state or member.injury == InjuryState.HEALTHY:
                        return
                    break
            unit.restore_crew_member(event.member_id, to_state=target_state)
            return
        unit.restore_crew_member(event.member_id)

    def _handle_equipment_breakdown(self, event: Any) -> None:
        """Observe breakdown; defer equipment mutation to MaintenanceEngine when bound."""
        unit = self._find_unit_by_id(event.unit_id)
        if unit is None:
            return
        maint = getattr(self._ctx, "maintenance_engine", None)
        if not (maint is not None and maint.has_record(event.unit_id, event.equipment_id)):
            for equip in getattr(unit, "equipment", []):
                if equip.equipment_id == event.equipment_id:
                    equip.operational = False
                    break
        # Check degraded equipment threshold
        equipment = getattr(unit, "equipment", [])
        if equipment:
            broken = sum(1 for e in equipment if not e.operational)
            cal = getattr(self._ctx, "calibration", None)
            threshold = cal.degraded_equipment_threshold if cal else 0.3
            if broken / len(equipment) > threshold:
                logger.debug(
                    "Unit %s degraded: %d/%d equipment broken (threshold %.1f%%)",
                    event.unit_id, broken, len(equipment), threshold * 100,
                )

    def _handle_maintenance_completed(self, event: Any) -> None:
        """Observe completion; defer equipment mutation to MaintenanceEngine when bound."""
        unit = self._find_unit_by_id(event.unit_id)
        if unit is None:
            return
        maint = getattr(self._ctx, "maintenance_engine", None)
        if maint is not None and maint.has_record(event.unit_id, event.equipment_id):
            return
        for equip in getattr(unit, "equipment", []):
            if equip.equipment_id == event.equipment_id:
                equip.operational = True
                break

    # ── Phase 65a: early warning ──────────────────────────────────────

    def _handle_missile_launch(self, event: Any) -> None:
        """Forward missile launch to early warning engine for detection."""
        ctx = self._ctx
        space = getattr(ctx, "space_engine", None)
        if space is None or space.early_warning_engine is None:
            return
        launcher = self._find_unit_by_id(event.launcher_id)
        if launcher is None:
            return
        pos = getattr(launcher, "position", None)
        if pos is None:
            return
        launcher_side = getattr(launcher, "side", None) or ""
        sim_time = ctx.clock.elapsed.total_seconds()
        for side_name in ctx.side_names():
            if side_name == launcher_side:
                continue
            detected, delay = space.early_warning_engine.check_launch_detection(
                pos.easting, pos.northing, side_name, sim_time,
            )
            if detected:
                logger.info(
                    "Early warning: missile launch detected (delay=%.1fs) for %s",
                    delay, side_name,
                )

    # ── Run ───────────────────────────────────────────────────────────

    def run(self) -> SimulationRunResult:
        """Run the simulation to completion (victory or max ticks).

        Returns
        -------
        SimulationRunResult
            Final result with ticks executed, duration, and victory info.
        """
        self._raise_if_runtime_failed()
        self._validate_runtime_bindings()
        run_error: BaseException | None = None
        try:
            if self._recorder is not None:
                self._recorder.start()

            game_over = False
            while not game_over:
                game_over = self.step()
            return self.finalize()
        except BaseException as exc:
            run_error = exc
            self._latch_runtime_failure(exc)
            raise
        finally:
            if self._recorder is not None:
                try:
                    self._recorder.stop()
                except BaseException as cleanup_exc:
                    if run_error is None:
                        self._latch_runtime_failure(cleanup_exc)
                        raise
                    logger.exception(
                        "Recorder cleanup failed after simulation run failure",
                    )

    def finalize(self) -> SimulationRunResult:
        """Return the public result after an authored or engine terminal step.

        Step-driven consumers use this method instead of inspecting private
        engine state.  Cancellation or a local consumer loop limit is not a
        terminal simulation result and therefore cannot be finalized.
        """
        self.assert_evidence_healthy()
        victory = self._last_victory
        if victory is None or not victory.game_over:
            raise RuntimeError(
                "Simulation cannot be finalized before a public terminal "
                "condition",
            )
        return SimulationRunResult(
            ticks_executed=self._ctx.clock.tick_count,
            duration_s=self._ctx.clock.elapsed.total_seconds(),
            victory_result=victory,
            execution_mode=self.execution_mode,
            suppressed_failures=self.suppressed_failures,
        )

    # ── Single step ──────────────────────────────────────────────────

    def step(self) -> bool:
        """Advance one interval and latch any failure after state commitment."""
        self._raise_if_runtime_failed()
        self._validate_runtime_bindings()
        initial_tick = self._ctx.clock.tick_count
        initial_resolution = self._resolution
        initial_tick_duration = self._ctx.clock.tick_duration
        try:
            return self._step_interval()
        except BaseException as exc:
            if (
                self._ctx.clock.tick_count != initial_tick
                or self._resolution is not initial_resolution
                or self._ctx.clock.tick_duration != initial_tick_duration
            ):
                self._latch_runtime_failure(exc)
            raise

    def _step_interval(self) -> bool:
        """Advance the prevalidated interval.

        Returns
        -------
        bool
            ``True`` if the simulation is over (victory or max ticks).
        """
        if self._last_victory.game_over:
            return True

        ctx = self._ctx
        clock = ctx.clock
        tick = clock.tick_count

        # Safety limit
        if tick >= self._config.max_ticks:
            logger.info("Max ticks (%d) reached — stopping", self._config.max_ticks)
            self._last_victory = self._stop_comparison(
                tick, ctx.units_by_side, getattr(ctx, "morale_states", None), capped=True,
            )
            return True

        # Select exactly one resolution and duration for this whole interval
        # without mutating live state.  Validation that can still reject the
        # interval uses this staged cadence; only a successful preflight may
        # commit the resolution and its clock duration.
        #
        # Divergence is checked before selection by the binding validation at
        # the start of ``step`` so a public clock mutation cannot be hidden by
        # a coincident transition.
        interval_resolution = self._select_resolution()
        prospective_dt = self._tick_durations[interval_resolution]

        # Validate imagery targets and fusion lifecycle against the
        # prospective logical time before the clock or any subsystem advances.
        # Reinforcements are independently preflighted by their runtime force
        # builder and the actual Space update validates the resulting roster.
        if (
            ctx.space_engine is not None
            and hasattr(ctx.space_engine, "preflight_update")
        ):
            fog_of_war = getattr(ctx, "fog_of_war", None)
            ctx.space_engine.preflight_update(
                prospective_dt,
                clock.elapsed.total_seconds() + prospective_dt,
                targets_by_side=ctx.units_by_side,
                intel_fusion=(
                    fog_of_war.intel_fusion
                    if fog_of_war is not None
                    else None
                ),
            )

        self._set_resolution(interval_resolution)
        self._validate_clock_resolution_binding()

        # 1. Advance clock
        clock.advance()
        tick = clock.tick_count
        dt = clock.tick_duration.total_seconds()
        timestamp = clock.current_time
        logistics_runtime = None
        logistics_enabled = False
        logistics_pre_positions: dict[str, tuple[float, float, float]] = {}
        logistics_active_unit_ids: set[str] = set()
        logistics_battle_unit_ids: set[str] = set()

        # Reinforcement arrivals are time-driven and must be checked at every
        # resolution before environment, resolution, or tactical work.
        self._campaign.check_reinforcements(
            ctx,
            clock.elapsed.total_seconds(),
        )

        # 1b. LOS cache management
        selective_los = (
            self._config.enable_selective_los_invalidation
            and ctx.los_engine is not None
            and hasattr(ctx.los_engine, "invalidate_cells")
        )
        if not selective_los and ctx.los_engine is not None and hasattr(ctx.los_engine, "clear_los_cache"):
            ctx.los_engine.clear_los_cache()

        # Phase 78a: update vegetation density for LOS blocking.
        # Under selective LOS invalidation, a change in vegetation density
        # invalidates all cached LOS ray marches so stale entries cannot leak
        # across seasonal transitions.
        if ctx.los_engine is not None and hasattr(ctx.los_engine, "set_vegetation_density"):
            _seasons_los = getattr(ctx, "seasons_engine", None)
            if _seasons_los is not None:
                try:
                    prev_veg_density = (
                        getattr(ctx.los_engine, "_vegetation_density", None)
                        if selective_los
                        else None
                    )
                    ctx.los_engine.set_vegetation_density(_seasons_los.current.vegetation_density)
                    if (
                        selective_los
                        and prev_veg_density is not None
                        and getattr(ctx.los_engine, "_vegetation_density", None) != prev_veg_density
                        and hasattr(ctx.los_engine, "clear_los_cache")
                    ):
                        ctx.los_engine.clear_los_cache()
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="terrain.los",
                        operation="set_vegetation_density",
                        exception=exc,
                    ):
                        raise

        # Record pre-move grid cells for selective LOS invalidation
        pre_move_cells: dict[str, tuple[int, int]] | None = None
        if selective_los:
            pre_move_cells = self._snapshot_unit_cells(ctx)

        # 2. Update environment
        self._update_environment(dt)

        # 2a. Capture pre-movement positions and pre-step battle participation
        # for enabled logistics (O(1) no-op when disabled).  The single fixed
        # logical logistics update runs after resolution-specific movement and
        # battle execution so each unit's real interval activity is charged
        # exactly once per logical interval across all resolutions.
        logistics_runtime = getattr(ctx, "logistics_runtime", None)
        logistics_enabled = (
            logistics_runtime is not None
            and logistics_runtime.enabled
        )
        if logistics_enabled:
            for unit in ctx.all_units():
                logistics_pre_positions[unit.entity_id] = (
                    float(unit.position.easting),
                    float(unit.position.northing),
                    float(unit.position.altitude),
                )
                if unit.status is UnitStatus.ACTIVE:
                    logistics_active_unit_ids.add(unit.entity_id)
            logistics_battle_unit_ids.update(
                unit_id
                for battle in self._battle.active_battles
                for unit_id in battle.unit_ids
            )

        # 2b. Scripted events (Phase 101) — fire at all resolutions,
        #     gated by elapsed time so tactical ticks during combat can
        #     trigger planned moments (mosque seizure, HBIED detonation).
        try:
            _elapsed = ctx.clock.elapsed.total_seconds()
            self._campaign.check_scripted_events(
                ctx,
                _elapsed,
                failure_handler=self._suppress_runtime_failure,
            )
        except Exception as exc:
            if not self._suppress_runtime_failure(
                subsystem="simulation.campaign",
                operation="check_scripted_events",
                exception=exc,
            ):
                raise

        # Phase 111 / REM-021: scheduled indirect fire observes every
        # already-committed boundary transition before movement, detection, or
        # autonomous combat, and debits Class V when logistics is enabled.
        if ctx.indirect_fire_engine is not None:
            tot_planned = (
                ctx.indirect_fire_engine.planned_attachment_keys
                if logistics_enabled
                else ()
            )
            tot_ammo_before = (
                logistics_runtime.snapshot_planned_weapon_ammunition(
                    tot_planned,
                    ctx.unit_weapons,
                )
                if tot_planned
                else {}
            )
            ctx.indirect_fire_engine.update_time_on_target(
                ctx.clock.elapsed.total_seconds(),
                timestamp,
            )
            if tot_ammo_before:
                logistics_runtime.sync_planned_weapon_ammunition(
                    tot_ammo_before,
                    tot_planned,
                    ctx.unit_weapons,
                    timestamp=timestamp,
                )

        # 3. Strategic logic (runs at all resolutions, but campaign
        #    manager internally gates on strategic tick intervals)
        if interval_resolution == TickResolution.STRATEGIC:
            self._campaign.update_strategic(
                ctx,
                dt,
                stage=MovementStage.STRATEGIC,
                failure_handler=self._suppress_runtime_failure,
            )
            if (
                ctx.aggregation_engine is not None
                and ctx.aggregation_engine.active_aggregates
            ):
                ctx.aggregation_engine.sync_proxy_positions(ctx)

            # Phase 24: Escalation update
            if ctx.escalation_engine is not None:
                self._update_escalation(dt)

        # Planning timers use elapsed logical time, so advance them exactly
        # once at every resolution before tactical OODA work.
        if ctx.planning_engine is not None:
            _cal_64b = getattr(ctx, "calibration", None)
            _c2_on = (
                _cal_64b is not None
                and _cal_64b.get("enable_c2_friction", False)
            )
            try:
                _plan_completions = ctx.planning_engine.update(
                    dt,
                    ts=timestamp,
                )
                if _plan_completions:
                    logger.debug(
                        "Planning completions: %d",
                        len(_plan_completions),
                    )
                    if _c2_on:
                        for _pid, _phase in _plan_completions:
                            try:
                                _next = ctx.planning_engine.advance_phase(_pid)
                                if _next == PlanningPhase.ISSUING_ORDERS:
                                    ctx.planning_engine.complete_planning(
                                        _pid,
                                        timestamp,
                                    )
                            except Exception as exc:
                                if not self._suppress_runtime_failure(
                                    subsystem="c2.planning",
                                    operation="advance_phase",
                                    exception=exc,
                                ):
                                    raise
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="c2.planning",
                    operation="update",
                    exception=exc,
                ):
                    raise

        if interval_resolution == TickResolution.STRATEGIC:
            # Phase 71a: compute sim time early — needed by sortie reset below
            _sim_time_s = ctx.clock.elapsed.total_seconds()

            # Phase 64c: ATO management — register aircraft + periodic generation
            if getattr(ctx, "ato_engine", None) is not None:
                _cal_64c = getattr(ctx, "calibration", None)
                _ato_c2 = _cal_64c is not None and _cal_64c.get("enable_c2_friction", False)
                # Phase 69a: daily sortie reset at day boundary
                _cur_day_69a = int(_sim_time_s / 86400)
                if self._last_ato_day < 0:
                    self._last_ato_day = _cur_day_69a
                if _cur_day_69a > self._last_ato_day:
                    ctx.ato_engine.reset_daily_sorties(_sim_time_s)
                    self._last_ato_day = _cur_day_69a
                try:
                    # Lazy aircraft registration (every strategic tick for simplicity)
                    for _side_units in ctx.units_by_side.values():
                        for _u in _side_units:
                            if (
                                getattr(_u, "domain", None) == Domain.AERIAL
                                and _u.status == UnitStatus.ACTIVE
                            ):
                                try:
                                    ctx.ato_engine.register_aircraft(
                                        AircraftAvailability(unit_id=_u.entity_id),
                                    )
                                except Exception as exc:
                                    if not self._suppress_runtime_failure(
                                        subsystem="c2.ato",
                                        operation="register_aircraft",
                                        exception=exc,
                                    ):
                                        raise
                    if _ato_c2:
                        _available = ctx.ato_engine.get_available_sorties(_sim_time_s)
                        logger.debug("ATO: %d sorties available at t=%.0fs", _available, _sim_time_s)
                    _ato_entries = ctx.ato_engine.generate_ato(
                        current_time_s=_sim_time_s,
                        timestamp=timestamp,
                    )
                    if _ato_entries:
                        logger.debug("ATO generated %d entries", len(_ato_entries))
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="c2.ato",
                        operation="generate",
                        exception=exc,
                    ):
                        raise

            # Phase 13 postmortem: aggregation/disaggregation
            if (ctx.aggregation_engine is not None
                    and ctx.aggregation_engine._config.enable_aggregation):
                battle_positions = self._compute_battle_positions(ctx)
                # Disaggregate first (units approaching battle)
                for agg_id in ctx.aggregation_engine.check_disaggregation_triggers(
                    ctx, battle_positions,
                ):
                    self._disaggregate_with_logistics_sync(
                        ctx,
                        agg_id,
                        logistics_enabled=logistics_enabled,
                        logistics_pre_positions=logistics_pre_positions,
                        logistics_active_unit_ids=logistics_active_unit_ids,
                    )
                # Then aggregate (distant non-battle units can be merged)
                active_battle_unit_ids = {
                    unit_id
                    for battle in self._battle.active_battles
                    for unit_id in battle.unit_ids
                }
                min_agg_units = ctx.aggregation_engine._config.min_units_to_aggregate
                for group in ctx.aggregation_engine.check_aggregation_candidates(
                    ctx, battle_positions,
                ):
                    eligible_group = [
                        uid for uid in group if uid not in active_battle_unit_ids
                    ]
                    if len(eligible_group) < min_agg_units:
                        continue
                    self._aggregate_with_logistics_sync(
                        ctx,
                        eligible_group,
                        logistics_enabled=logistics_enabled,
                        logistics_pre_positions=logistics_pre_positions,
                        logistics_active_unit_ids=logistics_active_unit_ids,
                    )

            # Detect new engagements
            new_battles = self._campaign.detect_engagements(ctx, self._battle)
            if new_battles:
                self._handle_new_battles(
                    ctx,
                    new_battles,
                    logistics_enabled=logistics_enabled,
                    logistics_battle_unit_ids=logistics_battle_unit_ids,
                )

        # 4b. Phase 55a: engagement detection at OPERATIONAL resolution
        # (prevents forces overshooting each other between STRATEGIC ticks).
        # Phase 57: Also run strategic movement at OPERATIONAL to prevent
        # deadlock — the closing range guard can hold resolution at
        # OPERATIONAL while forces are still beyond engagement range.
        # Without movement here, units freeze in the 15–30 km gap.
        if interval_resolution == TickResolution.OPERATIONAL:
            self._campaign.update_strategic(
                ctx,
                dt,
                stage=MovementStage.OPERATIONAL,
                failure_handler=self._suppress_runtime_failure,
            )
            if (
                ctx.aggregation_engine is not None
                and ctx.aggregation_engine.active_aggregates
            ):
                ctx.aggregation_engine.sync_proxy_positions(ctx)
                if ctx.aggregation_engine._config.enable_aggregation:
                    battle_positions = self._compute_battle_positions(ctx)
                    for agg_id in ctx.aggregation_engine.check_disaggregation_triggers(
                        ctx, battle_positions,
                    ):
                        self._disaggregate_with_logistics_sync(
                            ctx,
                            agg_id,
                            logistics_enabled=logistics_enabled,
                            logistics_pre_positions=logistics_pre_positions,
                            logistics_active_unit_ids=logistics_active_unit_ids,
                        )
            new_battles = self._campaign.detect_engagements(ctx, self._battle)
            if new_battles:
                self._handle_new_battles(
                    ctx,
                    new_battles,
                    logistics_enabled=logistics_enabled,
                    logistics_battle_unit_ids=logistics_battle_unit_ids,
                )

        # 5. Tactical logic (active battles)
        if interval_resolution == TickResolution.TACTICAL:
            # Disaggregate any aggregate proxy entering proximity of active
            # battles before reconciling tactical battle memberships.
            if (
                ctx.aggregation_engine is not None
                and ctx.aggregation_engine.active_aggregates
                and ctx.aggregation_engine._config.enable_aggregation
            ):
                battle_positions = self._compute_battle_positions(ctx)
                for agg_id in ctx.aggregation_engine.check_disaggregation_triggers(
                    ctx,
                    battle_positions,
                ):
                    self._disaggregate_with_logistics_sync(
                        ctx,
                        agg_id,
                        logistics_enabled=logistics_enabled,
                        logistics_pre_positions=logistics_pre_positions,
                        logistics_active_unit_ids=logistics_active_unit_ids,
                    )
            # Reconcile multi-battle membership topology (reinforcement join,
            # merge, split, and newly engaged sectors) BEFORE publishing the
            # tick's immutable targeting interval so targeting, OODA, movement,
            # combat, logistics, and checkpoints observe one exact topology.
            new_tactical_battles = self._battle.detect_engagement(
                ctx.units_by_side,
                engagement_range_m=self._battle._config.engagement_range_m,
                timestamp=timestamp,
                ctx=ctx,
            )
            if new_tactical_battles:
                self._handle_new_battles(
                    ctx,
                    new_tactical_battles,
                    logistics_enabled=logistics_enabled,
                    logistics_battle_unit_ids=logistics_battle_unit_ids,
                )

        active = (
            self._battle.active_battles
            if interval_resolution == TickResolution.TACTICAL
            else ()
        )
        if active:
            self._battle.validate_active_battle_disjointness()
            performance_transaction = self._battle.begin_performance_interval(dt_seconds=dt)
            try:
                active = self._battle.prepare_tactical_interval(
                    ctx,
                    active,
                    dt,
                    require_disjoint_memberships=True,
                )
                if logistics_enabled:
                    logistics_battle_unit_ids.update(
                        unit_id for battle in active for unit_id in battle.unit_ids
                    )
                self._battle.execute_ooda_interval(ctx, active, dt)
                for battle_idx, battle in enumerate(active):
                    with self._battle.interval_subsystem_scope(
                        advance=(battle_idx == 0),
                    ):
                        self._battle.execute_tick(ctx, battle, dt)
                    was_battle_active = battle.active
                    if self._battle.check_battle_termination(
                        battle,
                        ctx.units_by_side,
                        ctx=ctx,
                    ):
                        scan_prune_plan: FogOfWarScanPrunePlan | None = None
                        try:
                            scan_prune_plan = self._prepare_resolved_battle_scan_prune(
                                ctx,
                                battle,
                            )
                        except BaseException:
                            battle.active = was_battle_active
                            raise
                        try:
                            self._battle.resolve_battle(
                                battle,
                                ctx.units_by_side,
                                ctx=ctx,
                            )
                        except BaseException:
                            if scan_prune_plan is not None:
                                self._abort_resolved_battle_scan_prune(
                                    ctx,
                                    scan_prune_plan,
                                )
                            raise
                        if scan_prune_plan is not None:
                            self._commit_resolved_battle_scan_prune(
                                ctx,
                                scan_prune_plan,
                            )
                        logger.info(
                            "Battle %s resolved after %d ticks",
                            battle.battle_id,
                            battle.ticks_executed,
                        )
            except BaseException as exc:
                self._battle.poison_performance_interval(
                    performance_transaction,
                    reason=(f"production tactical interval failed: {type(exc).__name__}"),
                )
                raise
            else:
                self._battle.commit_performance_interval(
                    performance_transaction,
                )
            if (
                ctx.aggregation_engine is not None
                and ctx.aggregation_engine.active_aggregates
            ):
                ctx.aggregation_engine.sync_proxy_positions(ctx)

        # Phase 123 (REM-036): Synchronize destroyed HQ/relay status & mature in-flight orders
        comms_eng = getattr(ctx, "comms_engine", None)
        if comms_eng is not None and getattr(comms_eng, "topology_enabled", False):
            comms_eng.sync_unit_statuses(ctx.all_units(), timestamp=timestamp)
            order_prop = getattr(ctx, "order_propagation", None)
            if order_prop is not None and hasattr(order_prop, "advance_in_flight"):
                active_ids = [
                    u.entity_id
                    for u in ctx.all_units()
                    if u.status == UnitStatus.ACTIVE
                ]
                order_prop.advance_in_flight(
                    elapsed_s=float(clock.elapsed.total_seconds()),
                    timestamp=timestamp,
                    active_unit_ids=active_ids,
                )

        # 5a-pre. Phase 120 (REM-033): Runtime-owned POW lifecycle (processing,
        # Class I ration/water consumption from StockpileManager, guard fatigue,
        # deterministic escape hazard on LOGISTICS RNG, reachable-depot
        # evacuation). Runs before LogisticsRuntime._resupply() so POW Class I
        # draw is visible on the same resupply cadence; zero-cost no-op when no
        # active POW groups exist.
        prisoner_engine = getattr(ctx, "prisoner_engine", None)
        if prisoner_engine is not None:
            try:
                pow_groups = getattr(prisoner_engine, "groups", None)
                has_active_custody = (
                    True
                    if pow_groups is None
                    else any(
                        group.in_tactical_custody
                        for group in pow_groups.values()
                    )
                )
                weather_pow = getattr(ctx, "weather_engine", None)
                temp_c_pow = (
                    float(weather_pow.current.temperature)
                    if weather_pow is not None
                    else 20.0
                )
                prisoner_engine.update(
                    dt / 3600.0,
                    units=ctx.all_units() if has_active_custody else None,
                    stockpile_manager=ctx.stockpile_manager,
                    logistics_runtime=logistics_runtime,
                    temperature_c=temp_c_pow,
                    timestamp=timestamp,
                    elapsed_s=float(clock.elapsed.total_seconds()),
                    enable_supply_network=self._campaign.supply_network_enabled,
                )
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="logistics.prisoners",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # 5a. Fixed logical logistics cadence (all resolutions).  Runs once per
        # logical tick after movement and battle execution so every eligible
        # unit is charged once for its real activity and environment without
        # relying on Unit.speed or double-charging across multiple battles.
        if logistics_enabled:
            seasons = getattr(ctx, "seasons_engine", None)
            ground_state = (
                seasons.current.ground_state
                if seasons is not None
                else None
            )
            weather = getattr(ctx, "weather_engine", None)
            temperature_c = (
                float(weather.current.temperature)
                if weather is not None
                else None
            )
            defensive_sides = set(self._campaign._config.defensive_sides)
            cal_obj = getattr(ctx, "calibration", None)
            if cal_obj is not None:
                cal_defensive = cal_obj.get("defensive_sides", [])
                if cal_defensive:
                    defensive_sides.update(cal_defensive)
            logistics_runtime.update(
                dt_seconds=dt,
                interval_end=timestamp,
                interval_end_elapsed_seconds=(
                    clock.elapsed.total_seconds()
                ),
                units=ctx.all_units(),
                unit_weapons=ctx.unit_weapons,
                pre_tick_positions=logistics_pre_positions,
                active_unit_ids=logistics_active_unit_ids,
                active_battle_unit_ids=logistics_battle_unit_ids,
                defensive_sides=defensive_sides,
                ground_state=ground_state,
                temperature_c=temperature_c,
                enable_supply_network=(
                    self._campaign.supply_network_enabled
                ),
            )

        # 5b. Selective LOS invalidation after movement
        if selective_los and pre_move_cells is not None:
            post_move_cells = self._snapshot_unit_cells(ctx)
            dirty_cells: set[tuple[int, int]] = set()
            all_ids = set(pre_move_cells) | set(post_move_cells)
            for uid in all_ids:
                pre = pre_move_cells.get(uid)
                post = post_move_cells.get(uid)
                if pre != post:
                    if pre is not None:
                        dirty_cells.add(pre)
                    if post is not None:
                        dirty_cells.add(post)
            if dirty_cells:
                ctx.los_engine.invalidate_cells(dirty_cells)

        # 5c. Phase 137: Evaluate escalation ladder and political pressure on
        # operational/tactical ticks as well (strategic ticks invoke
        # _update_escalation above, which delegates here too).
        if (
            interval_resolution != TickResolution.STRATEGIC
            and ctx.escalation_engine is not None
        ):
            self._update_escalation_state(dt)

        # 5d. Phase 119 / REM-032: Advance guerrilla concealment lifecycle
        # (COIN population screening discovery, reconstitution re-emergence,
        # and terminal dispersal) in logical time across all resolutions.
        _uw_conceal = getattr(ctx, "unconventional_engine", None)
        if _uw_conceal is not None and getattr(_uw_conceal, "concealment_enabled", False):
            # When no tactical battle executed on this tick (e.g. a prior battle
            # terminated because the last overt guerrilla blended), purge any
            # lingering FOW contacts for concealed/dispersed units and clear the
            # stale prior-tick prepared targeting interval so SIDE_FOW never
            # leaks concealed positions after battle disengagement.
            if not active:
                _conceal_excluded = _uw_conceal.combat_excluded_unit_ids()
                _fow_conceal = getattr(ctx, "fog_of_war", None)
                if (
                    _conceal_excluded
                    and _fow_conceal is not None
                    and hasattr(_fow_conceal, "purge_concealed_contacts")
                ):
                    _purged = _fow_conceal.purge_concealed_contacts(_conceal_excluded)
                    if _purged > 0 and ctx.tactical_targeting is not None:
                        ctx.tactical_targeting.invalidate_prepared_interval()
            _uw_conceal.update_concealment(
                dt_seconds=dt,
                elapsed_s=float(clock.elapsed.total_seconds()),
                timestamp=timestamp,
                units_by_side=ctx.units_by_side,
                population_manager=getattr(ctx, "population_manager", None),
                cumulative_casualties=self._battle._cumulative_casualties,
            )

        # 6. Victory evaluation
        victory = self._evaluate_victory(tick)
        condition_met = victory.game_over
        if not condition_met and clock.elapsed.total_seconds() >= self._max_duration_s:
            victory = self._stop_comparison(
                tick, ctx.units_by_side, getattr(ctx, "morale_states", None), capped=False,
            )
        if victory.game_over:
            self._last_victory = victory

        # 7. Retain the recorder's historical snapshot cadence, including
        # fallback deadlines but excluding early evaluator stops.
        if self._recorder is not None:
            self._recorder.record_tick(tick, timestamp)
            interval = self._config.snapshot_interval_ticks
            if not condition_met and interval > 0 and tick % interval == 0:
                self._recorder.take_snapshot(
                    tick, timestamp, ctx.get_state,
                )

        # 8. A checkpoint is a resumable state, not a pre-terminal snapshot.
        interval = self._config.checkpoint_interval_ticks
        if interval > 0 and tick % interval == 0:
            self._checkpoints.append(self.get_state())

        return victory.game_over

    # ── Environment ──────────────────────────────────────────────────

    def _update_environment(self, dt: float) -> None:
        """Update environment engines for the current tick."""
        ctx = self._ctx
        clock = ctx.clock

        # Phase 44a: Fixed environment engine update calls — use actual
        # method signatures (update(dt_seconds), not step(clock)).
        if ctx.weather_engine is not None:
            try:
                ctx.weather_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="environment.weather",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # TimeOfDayEngine is query-only — no per-tick update needed.

        if ctx.sea_state_engine is not None:
            try:
                ctx.sea_state_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="environment.sea_state",
                    operation="update",
                    exception=exc,
                ):
                    raise

        if ctx.seasons_engine is not None and hasattr(ctx.seasons_engine, "update"):
            try:
                ctx.seasons_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="environment.seasons",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 61: Underwater acoustics engine (future-proofs per-tick update)
        _ua = getattr(ctx, "underwater_acoustics_engine", None)
        if _ua is not None:
            try:
                _ua.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="environment.underwater_acoustics",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 60: Obscurants engine (smoke/dust/fog drift + decay)
        if getattr(ctx, "obscurants_engine", None) is not None:
            try:
                ctx.obscurants_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="environment.obscurants",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 17: Space domain
        if ctx.space_engine is not None and hasattr(ctx.space_engine, "update"):
            from stochastic_warfare.space.isr import SpaceISRIntegrityError

            try:
                elapsed = clock.elapsed.total_seconds()
                fog_of_war = getattr(ctx, "fog_of_war", None)
                ctx.space_engine.update(
                    dt, elapsed,
                    em_environment=ctx.conditions_engine,
                    comms_engine=ctx.comms_engine,
                    targets_by_side=ctx.units_by_side,
                    timestamp=clock.current_time,
                    intel_fusion=(
                        fog_of_war.intel_fusion
                        if fog_of_war is not None
                        else None
                    ),
                )
            except SpaceISRIntegrityError:
                raise
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="space",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 18 / Phase 124 (REM-037): CBRN domain + scheduled actions
        if ctx.cbrn_engine is not None and hasattr(ctx.cbrn_engine, "update"):
            try:
                elapsed = clock.elapsed.total_seconds()
                _cal_cbrn = getattr(ctx, "calibration", None)
                _cbrn_env = False
                _cbrn_kw: dict = {
                    "unit_weapons": ctx.unit_weapons,
                    "morale_runtime": getattr(ctx, "morale_runtime", None),
                }
                if _cal_cbrn is not None:
                    _cbrn_kw["destruction_threshold"] = float(
                        _cal_cbrn.get("destruction_threshold", 0.5),
                    )
                    _cbrn_kw["disable_threshold"] = float(
                        _cal_cbrn.get("disable_threshold", 0.3),
                    )
                    _cbrn_env = _cal_cbrn.get("enable_cbrn_environment", False)
                    if _cbrn_env:
                        _cbrn_kw.update(
                            {
                                "enable_cbrn_environment": True,
                                "washout_coefficient": _cal_cbrn.cbrn_washout_coefficient,
                                "arrhenius_ea_j": _cal_cbrn.cbrn_arrhenius_ea,
                                "inversion_multiplier": _cal_cbrn.cbrn_inversion_multiplier,
                                "uv_degradation_rate": _cal_cbrn.cbrn_uv_degradation_rate,
                            },
                        )
                ctx.cbrn_engine.update(
                    dt, elapsed,
                    units_by_side=ctx.units_by_side,
                    weather_conditions=ctx.weather_engine,
                    classification=ctx.classification,
                    heightmap=ctx.heightmap,
                    time_of_day=ctx.time_of_day_engine,
                    timestamp=clock.current_time,
                    **_cbrn_kw,
                )
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="combat.cbrn",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 25: EW domain
        self._update_ew(dt)

        # Phase 123 (REM-036): Advance C2 communications network loads & node availability
        if ctx.comms_engine is not None:
            try:
                if getattr(ctx.comms_engine, "topology_enabled", False):
                    ctx.comms_engine.sync_unit_statuses(
                        ctx.all_units(),
                        timestamp=clock.current_time,
                    )
                ctx.comms_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="c2.communications",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 65b: SIGINT intercept pass (after EW, before fusion)
        self._run_sigint_intercepts()

        # Phase 52d: SIGINT fusion (after space + EW updates)
        self._fuse_sigint()

        # Phase 54: era-specific per-tick engine updates
        era = ctx.era_runtime_contract.era.value

        # Phase 54b: WW1 barrage engine update (advance/drift barrages)
        if era == "ww1":
            barrage_eng = getattr(ctx, "barrage_engine", None)
            if barrage_eng is not None:
                try:
                    trench_eng = getattr(ctx, "trench_engine", None)
                    barrage_eng.update(dt, trench_engine=trench_eng)
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="combat.barrage",
                        operation="update",
                        exception=exc,
                    ):
                        raise

        # Phase 54c: Napoleonic courier delivery
        if era == "napoleonic":
            courier_eng = getattr(ctx, "courier_engine", None)
            if courier_eng is not None:
                try:
                    sim_time = clock.elapsed.total_seconds()
                    delivered = courier_eng.update(sim_time)
                    if delivered:
                        logger.debug("Courier: %d messages delivered", len(delivered))
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="c2.courier",
                        operation="update",
                        exception=exc,
                    ):
                        raise

        # Phase 54d: Ancient formation transitions + naval oar fatigue + visual signals
        if era == "ancient_medieval":
            af_eng = getattr(ctx, "formation_ancient_engine", None)
            if af_eng is not None:
                try:
                    completed = af_eng.update(dt)
                    if completed:
                        logger.debug("Formation transitions completed: %s", completed)
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="entities.formation",
                        operation="update",
                        exception=exc,
                    ):
                        raise

            oar_eng = getattr(ctx, "naval_oar_engine", None)
            if oar_eng is not None:
                try:
                    oar_eng.update(dt)
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="movement.naval_oar",
                        operation="update",
                        exception=exc,
                    ):
                        raise

            vs_eng = getattr(ctx, "visual_signals_engine", None)
            if vs_eng is not None:
                try:
                    sim_time = clock.elapsed.total_seconds()
                    delivered = vs_eng.update(dt, sim_time)
                    if delivered:
                        logger.debug("Visual signals: %d delivered", len(delivered))
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="c2.visual_signals",
                        operation="update",
                        exception=exc,
                    ):
                        raise

        # Phase 44c / 56b / 126: Maintenance engine — single-authority
        # breakdowns, Class IX spares-driven repairs, and capability sync.
        if (
            self._campaign.maintenance_enabled
            and ctx.maintenance_engine is not None
        ):
            try:
                dt_hours = dt / 3600.0
                temp_c = 20.0
                if ctx.weather_engine is not None:
                    try:
                        temp_c = ctx.weather_engine.current.temperature
                    except Exception as exc:
                        if not self._suppress_runtime_failure(
                            subsystem="environment.weather",
                            operation="read_temperature",
                            exception=exc,
                        ):
                            raise
                maint_eng = ctx.maintenance_engine
                maint_eng.update(
                    dt_hours=dt_hours,
                    temperature_c=temp_c,
                    timestamp=ctx.clock.current_time,
                )
                if getattr(maint_eng, "runtime_owned", False):
                    maint_eng.reconcile_unit_interruptions(
                        stockpile_manager=ctx.stockpile_manager,
                        timestamp=ctx.clock.current_time,
                    )
                maint_eng.complete_repairs(
                    dt_hours=dt_hours,
                    timestamp=ctx.clock.current_time,
                )
                if getattr(maint_eng, "runtime_owned", False):
                    maint_eng.process_automatic_repairs(
                        stockpile_manager=ctx.stockpile_manager,
                        logistics_runtime=ctx.logistics_runtime,
                        enable_supply_network=self._campaign.supply_network_enabled,
                        timestamp=ctx.clock.current_time,
                    )
                    maint_eng.sync_unit_capabilities()
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="logistics.maintenance",
                    operation="update",
                    exception=exc,
                ):
                    raise

        # Phase 66a: mine persistence — battery decay for armed mines
        _cal_66 = getattr(ctx, "calibration", None)
        if _cal_66 is not None and _cal_66.get("enable_mine_persistence", False):
            _mine_eng = getattr(ctx, "mine_warfare_engine", None)
            if _mine_eng is not None:
                try:
                    _mine_eng.update_mine_persistence(dt / 3600.0)
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="combat.mine_warfare",
                        operation="update_persistence",
                        exception=exc,
                    ):
                        raise

            # Phase 66a: mine sweeping — minesweeper units clear nearby mines
            if _mine_eng is not None:
                for _side_units_ms in getattr(ctx, "units_by_side", {}).values():
                    for _u_ms in _side_units_ms:
                        if getattr(_u_ms, "status", None) != UnitStatus.ACTIVE:
                            continue
                        if "minesweep" in getattr(_u_ms, "unit_type", "").lower():
                            _pos_ms = getattr(_u_ms, "position", None)
                            if _pos_ms is not None:
                                try:
                                    from stochastic_warfare.combat.naval_mine import MineType
                                    _mine_eng.sweep_mines(
                                        _u_ms.entity_id, area_m2=500_000,
                                        mine_type=MineType.CONTACT,
                                        dt=dt, sweep_center=_pos_ms,
                                        sweep_radius_m=2000.0,
                                    )
                                except Exception as exc:
                                    if not self._suppress_runtime_failure(
                                        subsystem="combat.mine_warfare",
                                        operation="sweep_mines",
                                        exception=exc,
                                    ):
                                        raise

        # Phase 44c / Phase 125 (REM-038): Medical engine — casualty processing
        if ctx.medical_engine is not None:
            try:
                if getattr(ctx.medical_engine, "runtime_owned", False):
                    ctx.medical_engine.update(
                        dt / 3600.0,
                        ctx.clock.current_time,
                        units_by_id={u.entity_id: u for u in ctx.all_units()},
                        stockpile_manager=ctx.stockpile_manager,
                        elapsed_hours=ctx.clock.elapsed.total_seconds() / 3600.0,
                    )
                else:
                    ctx.medical_engine.update(
                        dt / 3600.0, ctx.clock.current_time,
                    )
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="medical",
                    operation="update",
                    exception=exc,
                ):
                    raise

    # ── EW ────────────────────────────────────────────────────────────

    def _update_ew(self, dt: float) -> None:
        """Update EW engines for the current tick."""
        ctx = self._ctx
        if ctx.ew_engine is not None and hasattr(ctx.ew_engine, "update"):
            try:
                ctx.ew_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="ew.jamming",
                    operation="update",
                    exception=exc,
                ):
                    raise
        if ctx.ew_decoy_engine is not None and hasattr(ctx.ew_decoy_engine, "update"):
            try:
                ctx.ew_decoy_engine.update(dt)
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="ew.decoy",
                    operation="update",
                    exception=exc,
                ):
                    raise

    # ── Phase 65b: SIGINT intercept pass ──────────────────────────────

    def _run_sigint_intercepts(self) -> None:
        """Run SIGINT collectors against enemy emitters."""
        ctx = self._ctx
        _cal_65 = getattr(ctx, "calibration", None)
        if _cal_65 is None or not _cal_65.get("enable_space_effects", False):
            return
        sigint = getattr(ctx, "sigint_engine", None)
        ew = getattr(ctx, "ew_engine", None)
        if sigint is None or ew is None:
            return
        collectors = getattr(sigint, "_collectors", {})
        if not collectors:
            return

        from stochastic_warfare.ew.emitters import Emitter, EmitterType, WaveformType

        timestamp = ctx.clock.current_time
        active_jammers = getattr(ew, "_jammers", {})

        for collector in collectors.values():
            # Update collector position from its unit
            unit = self._find_unit_by_id(collector.unit_id)
            if unit is not None:
                pos = getattr(unit, "position", None)
                if pos is not None:
                    collector.position = pos

            # Attempt intercept against each active jammer
            for jammer_id, jammer in active_jammers.items():
                if not getattr(jammer, "active", False):
                    continue
                # Synthesize Emitter from JammerInstance
                j_def = getattr(jammer, "definition", None)
                emitter = Emitter(
                    emitter_id=jammer_id,
                    unit_id=jammer_id,
                    emitter_type=EmitterType.JAMMER,
                    position=getattr(jammer, "position", Position(0, 0, 0)),
                    frequency_ghz=getattr(jammer, "target_frequency_ghz", 10.0) or (
                        (j_def.frequency_min_ghz + j_def.frequency_max_ghz) / 2.0
                        if j_def else 10.0
                    ),
                    bandwidth_ghz=j_def.bandwidth_ghz if j_def else 0.1,
                    power_dbm=j_def.power_dbm if j_def else 40.0,
                    antenna_gain_dbi=j_def.antenna_gain_dbi if j_def else 10.0,
                    waveform=WaveformType.CW,
                    active=True,
                    side="",
                )
                try:
                    sigint.attempt_intercept(collector, emitter, timestamp)
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="ew.sigint",
                        operation="attempt_intercept",
                        exception=exc,
                    ):
                        raise

    # ── Phase 52d: SIGINT fusion ──────────────────────────────────────

    def _fuse_sigint(self) -> None:
        """Fuse EW SIGINT without consuming the dedicated Space IMINT queue."""
        ctx = self._ctx
        # Phase 65a: gate on enable_space_effects
        _cal_65 = getattr(ctx, "calibration", None)
        if _cal_65 is None or not _cal_65.get("enable_space_effects", False):
            return
        _fow_65 = getattr(ctx, "fog_of_war", None)
        fusion = getattr(_fow_65, "intel_fusion", None) if _fow_65 is not None else None
        if fusion is None:
            return
        sigint_engine = getattr(ctx, "sigint_engine", None)
        if sigint_engine is None:
            return
        ew_raw = sigint_engine.get_recent_reports(clear=True)

        from stochastic_warfare.detection.intel_fusion import IntelReport, IntelSource

        # Convert SIGINTReport → IntelReport
        ew_reports: list[IntelReport] = []
        for r in ew_raw:
            if r.estimated_position is None:
                continue
            ew_reports.append(IntelReport(
                source=IntelSource.SIGINT,
                timestamp=r.timestamp or 0.0,
                reliability=0.7,
                target_position=r.estimated_position,
                position_uncertainty_m=r.position_uncertainty_m,
            ))

        if not ew_reports:
            return

        # Fuse for each side
        for side in ctx.side_names():
            try:
                fusion.fuse_sigint_tracks(
                    side, [], ew_reports,
                )
            except Exception as exc:
                if not self._suppress_runtime_failure(
                    subsystem="detection.intel_fusion",
                    operation="fuse_sigint_tracks",
                    exception=exc,
                ):
                    raise

    # ── Escalation ────────────────────────────────────────────────────

    def _update_escalation(self, dt: float) -> None:
        """Update escalation engines for the current tick.

        Runs after strategic AI tick, before engagement detection.
        Updates: escalation ladder, political pressure, consequences,
        war termination, insurgency, SOF, fire zones.
        """
        ctx = self._ctx
        timestamp = ctx.clock.current_time
        dt_hours = dt / 3600.0

        # Update incendiary fire zones
        if ctx.incendiary_engine is not None:
            ctx.incendiary_engine.update_fire_zones(dt)

            # Phase 78c: fire spread cellular automaton
            if (ctx.incendiary_engine._active_zones
                    and getattr(ctx, "classification", None) is not None
                    and getattr(getattr(ctx, "calibration", None), "get", None) is not None
                    and ctx.calibration.get("enable_fire_zones", False)):
                _veg_moist_78 = 0.5
                _wind_spd_78 = 0.0
                _wind_dir_78 = 0.0
                _seasons_78 = getattr(ctx, "seasons_engine", None)
                if _seasons_78 is not None:
                    _veg_moist_78 = _seasons_78.current.vegetation_moisture
                _wx_78 = getattr(ctx, "weather_engine", None)
                if _wx_78 is not None:
                    try:
                        _wind_spd_78 = _wx_78.current.wind.speed
                        _wind_dir_78 = _wx_78.current.wind.direction
                    except AttributeError:
                        pass
                ctx.incendiary_engine.spread_fire(
                    ctx.classification, _veg_moist_78, _wind_spd_78, _wind_dir_78, dt,
                )

        # Update SOF missions
        if ctx.sof_engine is not None:
            ctx.sof_engine.update(dt, timestamp)

        # Update insurgency with real data
        if ctx.insurgency_engine is not None:
            # Compute military presence from active units per side
            military_presence: dict[str, float] = {}
            for side_name, units in ctx.units_by_side.items():
                active_count = sum(1 for u in units if u.status == UnitStatus.ACTIVE)
                military_presence[side_name] = float(active_count)

            # Compute collateral from consequence engine if available
            collateral: dict[str, float] = {}
            if ctx.consequence_engine is not None and hasattr(ctx.consequence_engine, "get_collateral_by_region"):
                try:
                    collateral = ctx.consequence_engine.get_collateral_by_region()
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="escalation.consequences",
                        operation="get_collateral_by_region",
                        exception=exc,
                    ):
                        raise

            ctx.insurgency_engine.update_radicalization(
                dt_hours=dt_hours,
                collateral_by_region=collateral,
                military_presence_by_region=military_presence,
                economic_factor=0.5,
                aid_by_region={},
                psyop_by_region={},
                timestamp=timestamp,
            )

        self._update_escalation_state(dt)

        # Phase 55c-4: drone provocation — drones in contact can trigger
        # escalation level increase (strategic cadence only).
        drone_prob = getattr(ctx, "calibration", {}).get("drone_provocation_prob", None)
        if drone_prob is not None and ctx.escalation_engine is not None:
            _drone_rng = ctx.rng_manager.get_stream(
                __import__(
                    "stochastic_warfare.core.types", fromlist=["ModuleId"]
                ).ModuleId.CORE
            )
            for side_name, side_units in ctx.units_by_side.items():
                for u in side_units:
                    if u.status != UnitStatus.ACTIVE:
                        continue
                    _utype = getattr(u, "unit_type_id", "") or ""
                    if any(kw in _utype.lower() for kw in ("drone", "uav", "ucav", "unmanned")):
                        if _drone_rng.random() < drone_prob:
                            try:
                                ctx.escalation_engine.evaluate_trigger(
                                    trigger_type="drone_provocation",
                                    side=side_name,
                                    context={"unit_id": u.entity_id},
                                )
                            except Exception as exc:
                                if not self._suppress_runtime_failure(
                                    subsystem="escalation",
                                    operation="evaluate_drone_provocation",
                                    exception=exc,
                                ):
                                    raise
                        break  # one provocation check per side per tick

    _MORALE_ESCALATION_SCORES: dict[int, float] = {
        0: 1.0,   # STEADY
        1: 0.7,   # SHAKEN
        2: 0.35,  # BROKEN
        3: 0.1,   # ROUTED
        4: 0.0,   # SURRENDERED
    }

    def _update_escalation_state(self, dt: float) -> None:
        """Advance stalemate, political pressure, escalation ladder, and ceasefire checks.

        Deterministic and RNG-free for ladder and political pressure evaluation,
        allowing safe execution at STRATEGIC, OPERATIONAL, and TACTICAL cadences.
        """
        from stochastic_warfare.escalation.ladder import EscalationLadder

        ctx = self._ctx
        timestamp = ctx.clock.current_time
        dt_hours = dt / 3600.0
        sides = list(ctx.side_names())

        side_totals: dict[str, int] = {}
        side_casualties: dict[str, int] = {}
        for side_name in sides:
            side_units = ctx.units_by_side.get(side_name, [])
            active = sum(1 for u in side_units if u.status == UnitStatus.ACTIVE)
            total = len(side_units)
            side_totals[side_name] = total
            side_casualties[side_name] = total - active

        victory = getattr(self, "_victory", None)
        objectives = (
            list(victory._objectives.values())
            if victory is not None and hasattr(victory, "_objectives")
            else []
        )
        total_objectives = len(objectives)
        objectives_held: dict[str, int] = {
            side_name: sum(
                1
                for obj in objectives
                if obj.controlling_side == side_name and not obj.contested
            )
            for side_name in sides
        }

        ladder = (
            ctx.escalation_engine
            if isinstance(ctx.escalation_engine, EscalationLadder)
            else None
        )
        morale_states = getattr(ctx, "morale_states", None) or {}
        stockpile_manager = getattr(ctx, "stockpile_manager", None)
        commander_engine = getattr(ctx, "commander_engine", None)

        # Phase 53e + Phase 137: Stalemate, political pressure, and ladder transitions
        for side_name in sides:
            side_units = ctx.units_by_side.get(side_name, [])
            casualties = side_casualties[side_name]
            total = side_totals[side_name]
            enemy_casualties = sum(
                cas for other, cas in side_casualties.items() if other != side_name
            )

            stalemate_s = 0.0
            stalemate_indicator = 0.0
            if ladder is not None:
                stalemate_s = ladder.advance_stalemate(
                    side_name,
                    dt,
                    objectives_held=objectives_held[side_name],
                    total_objectives=total_objectives,
                    enemy_casualties=enemy_casualties,
                )
                stalemate_indicator = min(
                    1.0,
                    stalemate_s / ladder.config.desperation_weights.stalemate_normalize_s,
                )

            if ctx.political_engine is not None:
                try:
                    ctx.political_engine.update(
                        side=side_name,
                        dt_hours=dt_hours,
                        war_crime_count=0,
                        civilian_casualties=0,
                        prohibited_weapon_events=0,
                        media_visibility=0.3,
                        own_casualties=casualties,
                        stalemate_indicator=stalemate_indicator,
                        enemy_psyop_effectiveness=0.0,
                        perceived_existential_threat=0.0,
                        timestamp=timestamp,
                    )
                except Exception as exc:
                    if not self._suppress_runtime_failure(
                        subsystem="escalation.political",
                        operation="update",
                        exception=exc,
                    ):
                        raise

            if ladder is not None:
                if side_units:
                    avg_morale = sum(
                        self._MORALE_ESCALATION_SCORES.get(
                            int(morale_states[u.entity_id]), 1.0,
                        )
                        if u.entity_id in morale_states
                        else 1.0
                        for u in side_units
                    ) / len(side_units)
                else:
                    avg_morale = 1.0

                if (
                    side_units
                    and stockpile_manager is not None
                    and hasattr(stockpile_manager, "get_supply_state")
                ):
                    supply_vals: list[float] = []
                    for u in side_units:
                        try:
                            val = float(stockpile_manager.get_supply_state(u.entity_id))
                        except Exception as exc:
                            if not self._suppress_runtime_failure(
                                subsystem="logistics.stockpile",
                                operation="get_supply_state",
                                exception=exc,
                            ):
                                raise
                            val = 1.0
                        supply_vals.append(min(1.0, max(0.0, val)))
                    supply_state = sum(supply_vals) / len(supply_vals)
                else:
                    supply_state = 1.0

                domestic_pressure = 0.0
                if ctx.political_engine is not None and hasattr(
                    ctx.political_engine, "get_domestic",
                ):
                    raw_dom = ctx.political_engine.get_domestic(side_name)
                    if isinstance(raw_dom, (int, float)) and not isinstance(raw_dom, bool):
                        domestic_pressure = float(raw_dom)

                violation_tolerance = 0.0
                escalation_awareness = 0.0
                if (
                    side_units
                    and commander_engine is not None
                    and hasattr(commander_engine, "get_personality")
                ):
                    personalities = [
                        p
                        for u in side_units
                        if (p := commander_engine.get_personality(u.entity_id)) is not None
                    ]
                    if personalities:
                        violation_tolerance = sum(
                            p.doctrine_violation_tolerance for p in personalities
                        ) / len(personalities)
                        escalation_awareness = sum(
                            p.escalation_awareness for p in personalities
                        ) / len(personalities)

                desperation = ladder.compute_desperation(
                    side=side_name,
                    casualties_sustained=float(casualties),
                    initial_strength=float(total),
                    supply_state=supply_state,
                    avg_morale=avg_morale,
                    stalemate_duration_s=stalemate_s,
                    domestic_pressure=domestic_pressure,
                )
                ladder.evaluate_transition(
                    side=side_name,
                    desperation=desperation,
                    commander_violation_tolerance=violation_tolerance,
                    commander_escalation_awareness=escalation_awareness,
                    timestamp=timestamp,
                )

        # CollateralEngine is event-driven (record_damage is called on hits),
        # so it has no per-tick update here.

        # Check war termination
        if ctx.war_termination_engine is not None:
            if ctx.war_termination_engine.is_ceasefire_active():
                # Ceasefire freezes combat -- handled by victory evaluator
                pass

    # ── Battle positions (for aggregation) ─────────────────────────────

    def _disaggregate_with_logistics_sync(
        self,
        ctx: SimulationContext,
        agg_id: str,
        *,
        logistics_enabled: bool,
        logistics_pre_positions: dict[str, tuple[float, float, float]],
        logistics_active_unit_ids: set[str],
    ) -> list[str]:
        """Disaggregate an aggregate and propagate tick-level logistics context."""
        proxy_pre_pos: tuple[float, float, float] | None = None
        proxy_end_pos: tuple[float, float, float] | None = None
        proxy_was_active = False
        if logistics_enabled:
            proxy_pre_pos = logistics_pre_positions.get(agg_id)
            proxy_was_active = agg_id in logistics_active_unit_ids
            for unit in ctx.all_units():
                if unit.entity_id == agg_id:
                    proxy_end_pos = (
                        float(unit.position.easting),
                        float(unit.position.northing),
                        float(unit.position.altitude),
                    )
                    break

        assert ctx.aggregation_engine is not None
        restored_ids = ctx.aggregation_engine.disaggregate(
            agg_id,
            ctx,
            failure_handler=self._suppress_runtime_failure,
        )
        if logistics_enabled and restored_ids:
            if proxy_pre_pos is not None and proxy_end_pos is not None:
                dx = proxy_end_pos[0] - proxy_pre_pos[0]
                dy = proxy_end_pos[1] - proxy_pre_pos[1]
                dz = proxy_end_pos[2] - proxy_pre_pos[2]
            else:
                dx = dy = dz = 0.0
            unit_map = {unit.entity_id: unit for unit in ctx.all_units()}
            for uid in restored_ids:
                unit = unit_map.get(uid)
                if unit is None:
                    continue
                logistics_pre_positions[uid] = (
                    float(unit.position.easting) - dx,
                    float(unit.position.northing) - dy,
                    float(unit.position.altitude) - dz,
                )
                if proxy_was_active and unit.status is UnitStatus.ACTIVE:
                    logistics_active_unit_ids.add(uid)
        return restored_ids

    def _aggregate_with_logistics_sync(
        self,
        ctx: SimulationContext,
        group: list[str],
        *,
        logistics_enabled: bool,
        logistics_pre_positions: dict[str, tuple[float, float, float]],
        logistics_active_unit_ids: set[str],
    ) -> Any:
        """Aggregate a unit group and propagate tick-level logistics context."""
        group_pre_positions: list[tuple[float, float, float]] = []
        group_was_active = False
        constituent_moved = False
        if logistics_enabled:
            unit_map = {unit.entity_id: unit for unit in ctx.all_units()}
            for uid in group:
                pre_pos = logistics_pre_positions.get(uid)
                if pre_pos is not None:
                    group_pre_positions.append(pre_pos)
                    unit = unit_map.get(uid)
                    if unit is not None and (
                        float(unit.position.easting),
                        float(unit.position.northing),
                        float(unit.position.altitude),
                    ) != pre_pos:
                        constituent_moved = True
                if uid in logistics_active_unit_ids:
                    group_was_active = True

        assert ctx.aggregation_engine is not None
        agg = ctx.aggregation_engine.aggregate(
            group,
            ctx,
            failure_handler=self._suppress_runtime_failure,
        )
        if logistics_enabled and agg is not None:
            proxy_pos = (
                float(agg.position.easting),
                float(agg.position.northing),
                float(agg.position.altitude),
            )
            if not constituent_moved:
                logistics_pre_positions[agg.aggregate_id] = proxy_pos
            else:
                if group_pre_positions:
                    count = float(len(group_pre_positions))
                    centroid_pre = (
                        sum(pos[0] for pos in group_pre_positions) / count,
                        sum(pos[1] for pos in group_pre_positions) / count,
                        sum(pos[2] for pos in group_pre_positions) / count,
                    )
                else:
                    centroid_pre = proxy_pos
                logistics_pre_positions[agg.aggregate_id] = (
                    centroid_pre
                    if centroid_pre != proxy_pos
                    else (proxy_pos[0] - 1e-6, proxy_pos[1], proxy_pos[2])
                )
            if group_was_active:
                logistics_active_unit_ids.add(agg.aggregate_id)
        return agg

    def _validate_battle_resolution_fow_owner(
        self,
        ctx: SimulationContext,
    ) -> tuple[FogOfWarManager, DetectionEngine] | None:
        """Require an exact bound FOW/detection owner when FOW is enabled or present."""
        raw_enable_fow = ctx.calibration.get("enable_fog_of_war", False)
        if type(raw_enable_fow) is not bool:
            raise ValueError("enable_fog_of_war must be a strict boolean")
        fog_of_war = ctx.fog_of_war
        if fog_of_war is None:
            if raw_enable_fow:
                raise RuntimeError(
                    "Enabled fog-of-war requires a FogOfWarManager owner during battle resolution",
                )
            return None
        if type(fog_of_war) is not FogOfWarManager:
            raise TypeError(
                "SimulationContext.fog_of_war must be an exact FogOfWarManager during battle resolution",
            )
        detection_engine = ctx.detection_engine
        if type(detection_engine) is not DetectionEngine:
            raise ValueError(
                "FogOfWarManager requires an exact context DetectionEngine owner during battle resolution",
            )
        return fog_of_war, detection_engine

    def _build_resolved_battle_scan_prune_scope(
        self,
        ctx: SimulationContext,
        battle: BattleContext,
    ) -> BattleScanPruneScope | None:
        """Build the battle-scoped scan-history retirement scope for *battle*."""
        participant_unit_ids = frozenset(battle.unit_ids)
        if not participant_unit_ids:
            participant_unit_ids = frozenset(
                unit.entity_id
                for side in battle.involved_sides
                for unit in ctx.units_by_side.get(side, ())
            )
        if not participant_unit_ids:
            return None
        active_unit_ids = {
            unit.entity_id
            for side_units in ctx.units_by_side.values()
            for unit in side_units
            if unit.status == UnitStatus.ACTIVE
        }
        retired_unit_ids = frozenset(
            unit_id
            for unit_id in participant_unit_ids
            if unit_id not in active_unit_ids
        )
        protected_unit_ids = frozenset(
            unit_id
            for active_battle in self._battle.active_battles
            if active_battle.battle_id != battle.battle_id
            for unit_id in active_battle.unit_ids
        )
        return BattleScanPruneScope(
            battle_id=battle.battle_id,
            participant_unit_ids=participant_unit_ids,
            retired_unit_ids=retired_unit_ids,
            protected_unit_ids=protected_unit_ids,
        )

    def _prepare_resolved_battle_scan_prune(
        self,
        ctx: SimulationContext,
        battle: BattleContext,
    ) -> FogOfWarScanPrunePlan | None:
        """Stage battle-scoped FOW scan-history pruning before resolution commits."""
        owners = self._validate_battle_resolution_fow_owner(ctx)
        if owners is None:
            return None
        fog_of_war, detection_engine = owners
        authoritative_rng = ctx.rng_manager.get_stream(ModuleId.DETECTION)
        scope = self._build_resolved_battle_scan_prune_scope(ctx, battle)
        if scope is None:
            fog_of_war.validate_runtime_bindings(
                detection_engine=detection_engine,
                authoritative_rng=authoritative_rng,
            )
            return None
        return fog_of_war.prepare_battle_scan_prune(
            scope,
            expected_detection_engine=detection_engine,
            expected_rng=authoritative_rng,
        )

    @staticmethod
    def _commit_resolved_battle_scan_prune(
        ctx: SimulationContext,
        plan: FogOfWarScanPrunePlan,
    ) -> None:
        """Commit a prevalidated battle-scoped FOW scan-history prune plan."""
        fog_of_war = ctx.fog_of_war
        if type(fog_of_war) is not FogOfWarManager:
            raise TypeError(
                "SimulationContext.fog_of_war must be an exact FogOfWarManager",
            )
        fog_of_war.commit_prepared_battle_scan_prune(plan)

    @staticmethod
    def _abort_resolved_battle_scan_prune(
        ctx: SimulationContext,
        plan: FogOfWarScanPrunePlan,
    ) -> None:
        """Discard a staged battle-scoped FOW scan-history prune plan on failure."""
        fog_of_war = ctx.fog_of_war
        if type(fog_of_war) is FogOfWarManager:
            fog_of_war.abort_battle_scan_prune(plan)

    def _handle_new_battles(
        self,
        ctx: SimulationContext,
        new_battles: Sequence[Any],
        *,
        logistics_enabled: bool,
        logistics_battle_unit_ids: set[str],
    ) -> None:
        """Record logistics activity and auto-resolve qualifying minor battles."""
        if logistics_enabled:
            logistics_battle_unit_ids.update(
                unit_id
                for battle in new_battles
                for unit_id in battle.unit_ids
            )
        remaining = []
        for battle in sorted(new_battles, key=lambda item: item.battle_id):
            battle_units = self._battle._battle_units_by_side(
                battle,
                ctx.units_by_side,
            )
            total_units = sum(
                1
                for side in battle.involved_sides
                for unit in battle_units.get(side, ())
                if unit.status == UnitStatus.ACTIVE
            )
            if (
                self._battle._config.auto_resolve_enabled
                and self._battle._config.auto_resolve_max_units > 0
                and total_units <= self._battle._config.auto_resolve_max_units
            ):
                owners = self._validate_battle_resolution_fow_owner(ctx)
                if owners is not None:
                    fog_of_war, detection_engine = owners
                    fog_of_war.validate_runtime_bindings(
                        detection_engine=detection_engine,
                        authoritative_rng=ctx.rng_manager.get_stream(
                            ModuleId.DETECTION,
                        ),
                    )
                ar_rng = ctx.rng_manager.get_stream(ModuleId.CORE)
                self._battle.auto_resolve(
                    battle,
                    ctx.units_by_side,
                    ar_rng,
                    morale_states=ctx.morale_states,
                    clock=ctx.clock,
                    ctx=ctx,
                )
                if owners is not None:
                    fog_of_war, detection_engine = owners
                    scope = self._build_resolved_battle_scan_prune_scope(
                        ctx,
                        battle,
                    )
                    if scope is not None:
                        fog_of_war.prune_battle_scan_history(
                            scope,
                            expected_detection_engine=detection_engine,
                            expected_rng=ctx.rng_manager.get_stream(
                                ModuleId.DETECTION,
                            ),
                        )
            else:
                remaining.append(battle)
        if remaining:
            logger.debug(
                "New battle detected; tactical cadence begins next interval",
            )

    def _compute_battle_positions(self, ctx: SimulationContext) -> list[Position]:
        """Compute canonical per-battle centroid positions from ``battle.unit_ids``."""
        positions: list[Position] = []
        unit_by_id = {
            unit.entity_id: unit
            for side in sorted(ctx.units_by_side)
            for unit in ctx.units_by_side[side]
        }
        for battle in self._battle.active_battles:
            if not battle.unit_ids:
                continue
            eastings: list[float] = []
            northings: list[float] = []
            for unit_id in sorted(battle.unit_ids):
                unit = unit_by_id.get(unit_id)
                if unit is not None and unit.status == UnitStatus.ACTIVE:
                    eastings.append(unit.position.easting)
                    northings.append(unit.position.northing)
            if eastings:
                positions.append(Position(
                    sum(eastings) / len(eastings),
                    sum(northings) / len(northings),
                ))
        return positions

    # ── Selective LOS invalidation helpers ──────────────────────────────

    def _snapshot_unit_cells(self, ctx: SimulationContext) -> dict[str, tuple[int, int]]:
        """Snapshot current grid cell for each active unit (for dirty-cell tracking)."""
        cells: dict[str, tuple[int, int]] = {}
        if ctx.heightmap is None:
            return cells
        for side_units in ctx.units_by_side.values():
            for u in side_units:
                if u.status == UnitStatus.ACTIVE:
                    cells[u.entity_id] = ctx.heightmap.enu_to_grid(u.position)
        return cells

    # ── Resolution switching ─────────────────────────────────────────

    def _forces_within_closing_range(self) -> bool:
        """Phase 55a: Check if opposing forces are within closing range.

        Returns ``True`` when the minimum distance between any pair of
        opposing active units is less than
        ``engagement_range * resolution_closing_range_mult``.  This prevents
        the engine from escalating to STRATEGIC resolution when forces are
        approaching — avoiding 3600s ticks that overshoot the engagement
        detection window.
        """
        ctx = self._ctx
        uw_close = getattr(ctx, "unconventional_engine", None)
        conceal_excluded = (
            uw_close.combat_excluded_unit_ids()
            if uw_close is not None and hasattr(uw_close, "combat_excluded_unit_ids")
            else frozenset()
        )
        threshold = (
            self._campaign._config.engagement_detection_range_m
            * self._config.resolution_closing_range_mult
        )
        sides = list(ctx.units_by_side.keys())
        if len(sides) < 2:
            return False
        for i in range(len(sides)):
            units_a = [
                u for u in ctx.units_by_side[sides[i]]
                if u.status == UnitStatus.ACTIVE and u.entity_id not in conceal_excluded
            ]
            if not units_a:
                continue
            for j in range(i + 1, len(sides)):
                units_b = [
                    u for u in ctx.units_by_side[sides[j]]
                    if u.status == UnitStatus.ACTIVE and u.entity_id not in conceal_excluded
                ]
                if not units_b:
                    continue
                if (
                    len(units_a) * len(units_b) > 4096
                    and self._battle._min_distance is BattleManager._min_distance
                ):
                    pos_a = np.array(
                        [(u.position.easting, u.position.northing) for u in units_a],
                        dtype=np.float64,
                    )
                    pos_b = np.array(
                        [(u.position.easting, u.position.northing) for u in units_b],
                        dtype=np.float64,
                    )
                    if pos_a.shape[0] <= pos_b.shape[0]:
                        dists, idxs = cKDTree(pos_b).query(pos_a, k=1)
                        min_i = int(np.argmin(dists))
                        j_idx = int(idxs[min_i])
                        de = float(pos_a[min_i, 0] - pos_b[j_idx, 0])
                        dn = float(pos_a[min_i, 1] - pos_b[j_idx, 1])
                    else:
                        dists, idxs = cKDTree(pos_a).query(pos_b, k=1)
                        min_j = int(np.argmin(dists))
                        i_idx = int(idxs[min_j])
                        de = float(pos_a[i_idx, 0] - pos_b[min_j, 0])
                        dn = float(pos_a[i_idx, 1] - pos_b[min_j, 1])
                    min_dist = math.sqrt(de * de + dn * dn)
                else:
                    min_dist = self._battle._min_distance(units_a, units_b)
                if min_dist <= threshold:
                    return True
        return False

    def _select_resolution(self) -> TickResolution:
        """Return the next interval resolution without mutating live state.

        Phase 55a: Guards against STRATEGIC when forces are closing.
        """
        active = self._battle.active_battles
        if active:
            return TickResolution.TACTICAL
        # Phase 55a: Don't escalate to STRATEGIC if forces are approaching
        if self._forces_within_closing_range():
            return TickResolution.OPERATIONAL
        # Normal de-escalation
        if self._resolution == TickResolution.TACTICAL:
            return TickResolution.OPERATIONAL
        if self._resolution == TickResolution.OPERATIONAL:
            return TickResolution.STRATEGIC
        return self._resolution

    def _update_resolution(self) -> None:
        """Select and immediately apply the next interval resolution."""
        self._set_resolution(self._select_resolution())

    def _set_resolution(self, resolution: TickResolution) -> None:
        """Apply a new tick resolution."""
        if resolution == self._resolution:
            return
        old = self._resolution
        self._resolution = resolution
        new_dt = self._tick_durations[resolution]
        self._ctx.clock.set_tick_duration(timedelta(seconds=new_dt))
        logger.info(
            "Resolution switch: %s -> %s (%.1fs tick)",
            old.name, resolution.name, new_dt,
        )

    # ── Victory evaluation ───────────────────────────────────────────

    def _stop_comparison(
        self,
        tick: int,
        roster: dict[str, list[Unit]],
        morale: Mapping[str, MoraleState] | None,
        *,
        capped: bool,
    ) -> VictoryResult:
        """The raw comparison at a tick cap or implicit expiry, not an authored declaration."""
        uw_owner = getattr(self._ctx, "unconventional_engine", None)
        adv_kwargs: dict[str, Any] = {
            "morale_states": morale,
            "weights": getattr(self._ctx, "calibration", {}).get("victory_weights"),
        }
        if uw_owner is not None:
            adv_kwargs["concealment_owner"] = uw_owner
        result = VictoryEvaluator.evaluate_force_advantage(
            roster,
            **adv_kwargs,
        )
        reason = "Max ticks reached" if capped else "Time expired"
        return VictoryResult(
            game_over=True,
            winning_side=result.winning_side,
            condition_type="max_ticks" if capped else "time_expired",
            message=f"{reason} — {result.message}",
            tick=tick,
        )

    def _evaluate_victory(self, tick: int) -> VictoryResult:
        """Delegate to the victory evaluator if present."""
        if self._victory is None:
            return VictoryResult(game_over=False, tick=tick)

        ctx = self._ctx
        supply_states: dict[str, float] = {}
        if ctx.stockpile_manager is not None and hasattr(ctx.stockpile_manager, "get_supply_state"):
            for units in ctx.units_by_side.values():
                for u in units:
                    try:
                        supply_states[u.entity_id] = ctx.stockpile_manager.get_supply_state(u.entity_id)
                    except Exception as exc:
                        if not self._suppress_runtime_failure(
                            subsystem="logistics.stockpile",
                            operation="get_supply_state",
                            exception=exc,
                        ):
                            raise
                        supply_states[u.entity_id] = 1.0

        # Update objective control before checking victory
        uw_owner = getattr(ctx, "unconventional_engine", None)
        if uw_owner is not None:
            self._victory.update_objective_control(
                ctx.units_by_side,
                concealment_owner=uw_owner,
            )
            return self._victory.evaluate(
                clock=ctx.clock,
                units_by_side=ctx.units_by_side,
                morale_states=ctx.morale_states,
                supply_states=supply_states,
                concealment_owner=uw_owner,
            )

        self._victory.update_objective_control(ctx.units_by_side)

        return self._victory.evaluate(
            clock=ctx.clock,
            units_by_side=ctx.units_by_side,
            morale_states=ctx.morale_states,
            supply_states=supply_states,
        )

    # ── Checkpoint / restore ─────────────────────────────────────────

    @property
    def catalog_revision(self) -> str:
        """Resolved catalog SHA-256 bound when the runtime was constructed."""
        return self._catalog_revision

    def _check_live_catalog(self) -> None:
        if resolved_catalog_revision(self._ctx) != self._catalog_revision:
            raise ValueError("Runtime catalog changed after construction; checkpoint identity is stale")

    def _checkpoint_state_keys(self) -> frozenset[str]:
        """Return the current engine key topology without capturing state."""
        keys = {
            "checkpoint_version",
            "catalog_revision",
            "resolution",
            "context",
            "campaign",
            "battle",
            "last_ato_day",
            "last_victory",
        }
        if self._victory is not None:
            keys.add("victory")
        if self._recorder is not None:
            keys.add("recorder")
        return frozenset(keys)

    def get_state(self) -> dict[str, Any]:
        """Capture full engine state for checkpointing."""
        if not self._strict_mode:
            raise RuntimeError(
                "Degraded runtimes cannot create authoritative checkpoints",
            )
        self.assert_evidence_healthy()
        if self._ctx.morale_runtime is None:
            if self._ctx.all_units():
                raise RuntimeError(
                    "A non-empty engine runtime requires MoraleRuntime ownership",
                )
            if (
                self._ctx.rout_engine is not None
                and self._ctx.rout_engine.get_state().get("active_routs")
            ):
                raise RuntimeError(
                    "A null morale runtime cannot checkpoint active routes",
                )
            if (
                self._ctx.aggregation_engine is not None
                and self._ctx.aggregation_engine.get_state().get("aggregates")
            ):
                raise RuntimeError(
                    "A null morale runtime cannot checkpoint aggregates",
                )
        battle_state = self._battle.get_state()
        context_state = self._ctx.get_state(
            fow_observer_unit_ids=battle_state["fow_observer_unit_ids"],
            battle_lod_tiers=battle_state["lod_tiers"],
        )
        state: dict[str, Any] = {
            "checkpoint_version": _CHECKPOINT_VERSION,
            "catalog_revision": self._catalog_revision,
            "resolution": self._resolution.value,
            "context": context_state,
            "campaign": self._campaign.get_state(),
            "battle": battle_state,
            # Phase 72c: proper checkpoint of _last_ato_day
            "last_ato_day": self._last_ato_day,
            "last_victory": {
                "game_over": self._last_victory.game_over,
                "winning_side": self._last_victory.winning_side,
                "condition_type": self._last_victory.condition_type,
                "message": self._last_victory.message,
                "tick": self._last_victory.tick,
            },
        }
        if self._victory is not None:
            state["victory"] = self._victory.get_state()
        if self._recorder is not None:
            state["recorder"] = self._recorder.get_state()
        _validate_performance_checkpoint_integrity(
            context_state=context_state,
            performance_receipt=state["battle"]["performance_execution_receipt"],
            fog_of_war_enabled=(self._ctx.calibration.get("enable_fog_of_war", False) is True),
        )
        return state

    def set_state(self, state: dict[str, Any], *, legacy_catalog_revision: str | None = None) -> None:
        """Verify donor catalog identity before entering the state restore transaction.

        For digestless format 118 or bounded versionless inputs, the caller
        must supply a trusted digest recorded independently for the donor.
        Format 119 and current-format inputs can never substitute a
        caller-supplied digest.
        """
        if not self._strict_mode:
            raise RuntimeError(
                "Degraded runtimes cannot restore authoritative checkpoints",
            )
        if not isinstance(state, dict):
            raise ValueError("Checkpoint engine state must be a mapping")
        has_checkpoint_version = "checkpoint_version" in state
        checkpoint_version = state.get("checkpoint_version")
        if has_checkpoint_version and (
            type(checkpoint_version) is not int
            or checkpoint_version not in (118, 119, _CHECKPOINT_VERSION)
        ):
            raise ValueError(
                "Unsupported checkpoint version "
                f"{checkpoint_version!r}; expected {_CHECKPOINT_VERSION}",
            )
        if checkpoint_version in (119, _CHECKPOINT_VERSION):
            if legacy_catalog_revision is not None:
                raise ValueError("Current checkpoint must use its embedded catalog_revision")
            digest = state.get("catalog_revision")
        else:
            if "catalog_revision" in state:
                raise ValueError("Legacy checkpoint cannot contain an embedded catalog_revision")
            if legacy_catalog_revision is None:
                raise ValueError("Legacy checkpoint lacks catalog_revision; trusted donor catalog revision required")
            digest = legacy_catalog_revision
        if type(digest) is not str or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Checkpoint catalog_revision must be a 64-character lowercase SHA-256 digest")
        if digest != self._catalog_revision:
            raise ValueError("Checkpoint catalog_revision does not match the runtime catalog")
        self.assert_evidence_healthy()
        if (
            checkpoint_version not in (119, _CHECKPOINT_VERSION)
            and getattr(self._ctx.config, "escalation_config", None) is not None
        ):
            raise ValueError(
                "Legacy checkpoints cannot restore a runtime with "
                "escalation_config enabled",
            )
        if (
            checkpoint_version not in (119, _CHECKPOINT_VERSION)
            and getattr(self._ctx.config, "dew_config", None) is not None
        ):
            raise ValueError(
                "Legacy checkpoints cannot restore a runtime with "
                "dew_config enabled",
            )
        allow_legacy_checkpoint = checkpoint_version is None
        allow_legacy_inline_membership = checkpoint_version != _CHECKPOINT_VERSION
        if (
            allow_legacy_checkpoint
            and getattr(
                getattr(self._ctx.config, "logistics", None),
                "enabled",
                False,
            )
        ):
            raise ValueError(
                "Versionless checkpoints cannot restore a logistics-enabled "
                "runtime",
            )
        if (
            allow_legacy_checkpoint
            and getattr(
                getattr(self._ctx.config, "space_config", None),
                "enable_space",
                False,
            )
        ):
            raise ValueError(
                "Versionless checkpoints cannot restore a space-enabled "
                "runtime",
            )
        if (
            allow_legacy_checkpoint
            and self._ctx.indirect_fire_engine is not None
            and self._ctx.indirect_fire_engine.has_declared_time_on_target_missions
        ):
            raise ValueError(
                "Versionless checkpoints cannot restore a runtime with "
                "declared time-on-target missions",
            )
        if not allow_legacy_checkpoint:
            expected_engine_keys = set(self._checkpoint_state_keys())
            if checkpoint_version == 118:
                expected_engine_keys.remove("catalog_revision")
            actual_engine_keys = set(state)
            if actual_engine_keys != expected_engine_keys:
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} engine key "
                    "topology does not "
                    "match the runtime: "
                    f"missing={sorted(expected_engine_keys - actual_engine_keys)!r}, "
                    f"extra={sorted(actual_engine_keys - expected_engine_keys)!r}",
                )
        context_state = state.get("context")
        if not isinstance(context_state, dict):
            raise ValueError("Checkpoint context must be a mapping")
        raw_checkpoint_config = context_state.get("config")
        if isinstance(raw_checkpoint_config, dict):
            raw_calibration_overrides = raw_checkpoint_config.get(
                "calibration_overrides",
            )
            if isinstance(raw_calibration_overrides, dict):
                resolve_supported_runtime_performance_flags(
                    raw_calibration_overrides,
                )
        raw_checkpoint_calibration = context_state.get("calibration")
        if isinstance(raw_checkpoint_calibration, dict):
            resolve_supported_runtime_performance_flags(
                raw_checkpoint_calibration,
            )
        declared_sides = {
            side.side
            for side in self._ctx.config.sides
        }
        if (
            allow_legacy_checkpoint
            and self._ctx.movement_diagnostics is not None
            and "movement_diagnostics" not in context_state
        ):
            legacy_clock = context_state.get("clock")
            legacy_tick = (
                legacy_clock.get("tick_count")
                if isinstance(legacy_clock, dict)
                else None
            )
            if (
                isinstance(legacy_tick, bool)
                or not isinstance(legacy_tick, int)
                or legacy_tick != 0
                or (
                    self._ctx.movement_diagnostics
                    .total_observation_count
                    != 0
                )
            ):
                raise ValueError(
                    "Versionless checkpoints cannot omit movement diagnostics "
                    "after simulation start",
                )
        if not allow_legacy_checkpoint:
            required_morale_keys = {"morale_runtime"}
            missing_morale_keys = sorted(
                required_morale_keys - set(context_state),
            )
            if missing_morale_keys:
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} context is "
                    "missing required "
                    f"morale state: {missing_morale_keys!r}",
                )
            expected_context_keys = set(self._ctx.checkpoint_state_keys())
            actual_context_keys = set(context_state)
            if actual_context_keys != expected_context_keys:
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} context key "
                    "topology does not "
                    "match the runtime: "
                    f"missing={sorted(expected_context_keys - actual_context_keys)!r}, "
                    f"extra={sorted(actual_context_keys - expected_context_keys)!r}",
                )
            raw_morale_runtime = context_state["morale_runtime"]
            if self._ctx.morale_runtime is None and raw_morale_runtime is not None:
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} contains "
                    "morale-runtime state for a context without MoraleRuntime",
                )
            if self._ctx.morale_runtime is not None and not isinstance(
                raw_morale_runtime,
                dict,
            ):
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} must contain "
                    "a morale-runtime mapping for this runtime",
                )

        raw_resolution = state["resolution"]
        if (
            isinstance(raw_resolution, bool)
            or not isinstance(raw_resolution, int)
        ):
            raise ValueError(
                "Checkpoint resolution must be a strict integer enum",
            )
        try:
            new_resolution = TickResolution(raw_resolution)
        except ValueError as exc:
            raise ValueError(
                f"Checkpoint resolution is unknown: {raw_resolution!r}",
            ) from exc
        new_dt = self._tick_durations[new_resolution]
        saved_dt = context_state["clock"]["tick_duration_seconds"]
        if (
            isinstance(saved_dt, bool)
            or not isinstance(saved_dt, (int, float))
            or float(saved_dt) != float(new_dt)
        ):
            raise ValueError(
                "Checkpoint resolution and clock tick duration disagree: "
                f"{new_resolution.name} requires {new_dt}s, got {saved_dt}s",
            )
        raw_last_victory = state.get("last_victory")
        if raw_last_victory is None and allow_legacy_checkpoint:
            staged_last_victory = VictoryResult(game_over=False)
        else:
            expected_victory_keys = {
                "game_over",
                "winning_side",
                "condition_type",
                "message",
                "tick",
            }
            if (
                not isinstance(raw_last_victory, dict)
                or set(raw_last_victory) != expected_victory_keys
            ):
                raise ValueError(
                    "Checkpoint last_victory has invalid key topology",
                )
            game_over = raw_last_victory["game_over"]
            tick = raw_last_victory["tick"]
            text_fields = (
                "winning_side",
                "condition_type",
                "message",
            )
            if not isinstance(game_over, bool):
                raise ValueError(
                    "Checkpoint last_victory.game_over must be boolean",
                )
            if (
                isinstance(tick, bool)
                or not isinstance(tick, int)
                or tick < 0
            ):
                raise ValueError(
                    "Checkpoint last_victory.tick must be non-negative integer",
                )
            if any(
                not isinstance(raw_last_victory[field], str)
                or raw_last_victory[field]
                != raw_last_victory[field].strip()
                for field in text_fields
            ):
                raise ValueError(
                    "Checkpoint last_victory text fields must be trimmed strings",
                )
            checkpoint_tick = context_state["clock"]["tick_count"]
            if game_over and tick != checkpoint_tick:
                raise ValueError(
                    "Terminal checkpoint victory tick disagrees with clock",
                )
            if game_over and (
                raw_last_victory["winning_side"]
                not in declared_sides | {"draw"}
                or raw_last_victory["condition_type"]
                not in PRODUCTION_TERMINAL_CONDITION_TYPES
                or not raw_last_victory["message"]
            ):
                raise ValueError(
                    "Terminal checkpoint victory result is not a supported "
                    "runtime outcome",
                )
            if not game_over and (
                tick != 0
                or any(raw_last_victory[field] for field in text_fields)
            ):
                raise ValueError(
                    "Nonterminal checkpoint has populated victory state",
                )
            staged_last_victory = VictoryResult(**raw_last_victory)

        raw_last_ato_day = state.get("last_ato_day", -1)
        if (
            isinstance(raw_last_ato_day, bool)
            or not isinstance(raw_last_ato_day, int)
            or raw_last_ato_day < -1
        ):
            raise ValueError(
                "Checkpoint last_ato_day must be a strict integer >= -1",
            )

        # Stage every owner before any clock, RNG, roster, loadout, manager,
        # recorder, or engine-scalar state is mutated.
        campaign_state = state.get("campaign", {})
        campaign_plan = self._campaign.stage_state(
            campaign_state,
            allow_legacy=allow_legacy_checkpoint,
        )

        raw_forces = context_state.get("units_by_side", {})
        expected_unit_ids = {
            raw_unit["entity_id"]
            for raw_units in raw_forces.values()
            for raw_unit in raw_units
        }
        expected_sides = set(raw_forces)
        raw_ooda = context_state.get("ooda_engine", {})
        raw_commanders = (
            raw_ooda.get("commanders", {})
            if isinstance(raw_ooda, dict)
            else {}
        )
        required_assessment_ids = {
            unit_id
            for unit_id, raw_commander in raw_commanders.items()
            if (
                isinstance(raw_commander, dict)
                and raw_commander.get("phase") in {1, 2}
            )
        }
        expired_decide_ids = {
            unit_id
            for unit_id, raw_commander in raw_commanders.items()
            if (
                isinstance(raw_commander, dict)
                and raw_commander.get("phase") == 2
                and not isinstance(raw_commander.get("phase_timer"), bool)
                and isinstance(raw_commander.get("phase_timer"), (int, float))
                and raw_commander["phase_timer"] <= 0.0
                and not isinstance(raw_commander.get("phase_duration"), bool)
                and isinstance(
                    raw_commander.get("phase_duration"),
                    (int, float),
                )
                and raw_commander["phase_duration"] > 0.0
            )
        }
        raw_planning = context_state.get("planning_engine", {})
        raw_planning_states = (
            raw_planning.get("states", {})
            if isinstance(raw_planning, dict)
            else {}
        )
        raw_battle_state = state.get("battle", {})
        raw_pending_decisions = (
            raw_battle_state.get("pending_decisions", {})
            if isinstance(raw_battle_state, dict)
            else {}
        )
        pending_decide_ids = (
            set(raw_pending_decisions)
            if isinstance(raw_pending_decisions, dict)
            else set()
        )
        planning_decide_ids = (
            set(raw_planning_states)
            if isinstance(raw_planning_states, dict)
            else set()
        )
        # Pending propagation state and an active planning process are the two
        # wire-visible proofs that an expired DECIDE completion is genuinely
        # deferred.  Intersecting with the OODA state avoids claiming unrelated
        # expired commanders while still making pending/non-expired tampering
        # fail the battle-stage subset check.
        deferred_ooda_ids = expired_decide_ids & (
            pending_decide_ids | planning_decide_ids
        )
        raw_checkpoint_start = context_state["clock"]["start"]
        raw_checkpoint_time = context_state["clock"]["current"]
        try:
            checkpoint_start = datetime.fromisoformat(raw_checkpoint_start)
            checkpoint_time = datetime.fromisoformat(raw_checkpoint_time)
            checkpoint_elapsed_s = (
                checkpoint_time - checkpoint_start
            ).total_seconds()
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Checkpoint clock timestamps must be compatible ISO values",
            ) from exc
        checkpoint_tick = context_state["clock"]["tick_count"]
        if (
            isinstance(checkpoint_tick, bool)
            or not isinstance(checkpoint_tick, int)
            or checkpoint_tick < 0
        ):
            raise ValueError(
                "Checkpoint clock tick_count must be a non-negative strict "
                "integer",
            )
        if (
            not math.isfinite(checkpoint_elapsed_s)
            or checkpoint_elapsed_s < 0.0
            or (checkpoint_tick == 0 and checkpoint_elapsed_s != 0.0)
            or (checkpoint_tick > 0 and checkpoint_elapsed_s <= 0.0)
        ):
            raise ValueError(
                "Checkpoint clock tick count and logical time are "
                "inconsistent",
            )
        effective_performance_flags = resolve_supported_runtime_performance_flags(
            self._ctx.calibration,
        )
        if (
            allow_legacy_checkpoint
            and checkpoint_tick > 0
            and (effective_performance_flags.enable_scan_scheduling or effective_performance_flags.enable_lod)
        ):
            raise ValueError(
                "Versionless checkpoints cannot reconstruct Phase 118 scan or LOD cadence after simulation start",
            )
        self._campaign.validate_checkpoint_roster(
            campaign_state,
            context_state,
            allow_legacy=allow_legacy_checkpoint,
            staged_plan=campaign_plan,
            checkpoint_elapsed_s=checkpoint_elapsed_s,
            checkpoint_tick=checkpoint_tick,
        )
        battle_plan = self._battle.stage_state(
            state.get("battle", {}),
            allow_legacy=allow_legacy_checkpoint,
            expected_unit_ids=expected_unit_ids,
            expected_sides=expected_sides,
            required_assessment_ids=required_assessment_ids,
            checkpoint_time=checkpoint_time,
            checkpoint_elapsed_s=checkpoint_elapsed_s,
            deferred_ooda_ids=deferred_ooda_ids,
        )
        raw_targeting = context_state.get("tactical_targeting")
        if raw_targeting is None:
            if not allow_legacy_checkpoint:
                raise ValueError(
                    f"Checkpoint version {_CHECKPOINT_VERSION} context is "
                    "missing required tactical_targeting state",
                )
            if (
                checkpoint_tick != 0
                or checkpoint_elapsed_s != 0.0
            ):
                raise ValueError(
                    "Versionless checkpoints may omit tactical targeting "
                    "only at pristine tick 0 before targeting preparation",
                )
            targeting_memberships = None
            require_current_targeting_interval = False
        else:
            (
                targeting_memberships,
                require_current_targeting_interval,
            ) = _checkpoint_targeting_memberships(
                targeting_checkpoint_interval_from_state(raw_targeting),
                battle_plan=battle_plan,
                checkpoint_tick=checkpoint_tick,
                checkpoint_elapsed_s=checkpoint_elapsed_s,
            )
        context_plan = self._ctx.stage_state(
            context_state,
            allow_legacy_morale=allow_legacy_checkpoint,
            allow_legacy_inline_membership=allow_legacy_inline_membership,
            targeting_battle_memberships=targeting_memberships,
            require_current_targeting_interval=(require_current_targeting_interval),
            fow_observer_unit_ids=battle_plan.fow_observer_unit_ids,
            battle_lod_tiers=battle_plan.lod_tiers,
        )
        performance_evidence_state = context_plan.state
        if allow_legacy_checkpoint:
            performance_evidence_state = {
                "fog_of_war": {
                    "cadence": {
                        "complete_from_tick_zero": False,
                        "committed_ordinal": 0,
                    },
                },
                "rng": {
                    "indexed_fow": {
                        "complete_from_tick_zero": False,
                        "transcript": {
                            "committed_interval_count": 0,
                            "committed_entry_count": 0,
                        },
                    },
                },
            }
        _validate_performance_checkpoint_integrity(
            context_state=performance_evidence_state,
            performance_receipt=(battle_plan.performance_execution_receipt.receipt),
            fog_of_war_enabled=(self._ctx.calibration.get("enable_fog_of_war", False) is True),
        )
        victory_plan = (
            self._victory.stage_state(
                state["victory"],
                expected_sides=expected_sides,
            )
            if self._victory is not None and "victory" in state
            else None
        )
        recorder_plan = (
            self._recorder.stage_state(
                state["recorder"],
                allow_legacy=allow_legacy_checkpoint,
                expected_current_tick=checkpoint_tick,
            )
            if self._recorder is not None and "recorder" in state
            else None
        )
        if self._victory is None and "victory" in state:
            raise ValueError(
                "Checkpoint contains victory state for a runtime without "
                "a victory evaluator",
            )
        if self._recorder is None and "recorder" in state:
            raise ValueError(
                "Checkpoint contains recorder state for a runtime without "
                "a recorder",
            )

        with self._guard_restore_commit():
            self._ctx.commit_state(context_plan)
            self._resolution = new_resolution
            self._ctx.clock.set_tick_duration(timedelta(seconds=new_dt))
            self._battle.commit_state(battle_plan)
            self._last_ato_day = raw_last_ato_day
            self._last_victory = staged_last_victory

            if victory_plan is not None:
                self._victory.commit_state(victory_plan)
            if recorder_plan is not None:
                self._recorder.commit_state(recorder_plan)
            self._validate_runtime_bindings()
            # Install scheduler completion only after the other fallible writers
            # and binding checks. Never consume a future event on failed restore.
            self._campaign.commit_state(campaign_plan)

    @contextmanager
    def _guard_restore_commit(self) -> Iterator[None]:
        """Close a session on a late failure when its owners have no shared undo.

        Staging errors remain recoverable. Once writes start, the live clock,
        roster, recorder and campaign may refer to different logical instants.
        Only a fresh session can safely retry the checkpoint in that case.
        """
        try:
            yield
        except BaseException as exc:
            self._latch_runtime_failure(exc)
            raise

    def checkpoint(self) -> bytes:
        """Serialize engine state to bytes."""
        state = self.get_state()
        return json.dumps(
            state,
            cls=NumpyEncoder,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    def restore(self, data: bytes, *, legacy_catalog_revision: str | None = None) -> None:
        """Restore serialized state; legacy evidence rules are the same as for set_state."""
        state = decode_checkpoint_json(
            data,
            allow_versionless_weapon_sentinels=True,
        )
        self.set_state(state, legacy_catalog_revision=legacy_catalog_revision)
