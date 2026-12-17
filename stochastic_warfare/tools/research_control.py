"""Single-owner, in-process experiment control over a strict production session.

Pass the exact object returned by ``observe()`` to ``execute``. Every accepted
action consumes it, even when the logical clock does not move. Checkpoints
cover the engine only; researchers own any external decision policy state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha256

from stochastic_warfare.simulation.engine import RuntimeExecutionMode
from stochastic_warfare.simulation.runtime import (
    CodeRevision,
    EraProvenance,
    PreparedScenario,
    PreparedVariant,
)
from stochastic_warfare.simulation.terminal import TerminalOutcome


class ControlAction(Enum):
    ADVANCE = "advance"
    CHECKPOINT = "checkpoint"
    HALT = "halt"


@dataclass(frozen=True, slots=True)
class ResearchIdentity:
    variant_id: str
    seed: int
    max_ticks: int
    source_fingerprint: str
    config_fingerprint: str
    code_revision: CodeRevision
    data_revision: str
    catalog_revision: str
    era_provenance: EraProvenance


@dataclass(frozen=True, slots=True)
class ResearchObservation:
    identity: ResearchIdentity
    tick: int
    elapsed_s: float
    roster_counts: tuple[tuple[str, int], ...]
    halted: bool = False
    outcome: TerminalOutcome | None = None


@dataclass(frozen=True, slots=True)
class ControlReceipt:
    action: ControlAction
    before: ResearchObservation
    after: ResearchObservation
    checkpoint: bytes | None = field(default=None, repr=False)
    checkpoint_sha256: str | None = None


class ResearchController:
    """Build a fresh session, optionally continuing a trusted CHECKPOINT receipt."""

    def __init__(
        self,
        prepared: PreparedScenario,
        variant: str | PreparedVariant,
        seed: int,
        max_ticks: int,
        *,
        resume: ControlReceipt | None = None,
    ) -> None:
        self._session = session = prepared.build(
            variant,
            seed,
            max_ticks,
            record_events=False,
            execution_mode=RuntimeExecutionMode.STRICT,
        )
        self._identity = ResearchIdentity(
            session.variant_id,
            session.seed,
            session.max_ticks,
            session.source_fingerprint,
            session.config_fingerprint,
            session.code_revision,
            session.data_revision,
            session.catalog_revision,
            session.era_provenance,
        )
        if resume is not None:
            if (
                resume.action is not ControlAction.CHECKPOINT
                or resume.before != resume.after
                or resume.after.halted
                or resume.after.outcome is not None
                or resume.after.identity != self._identity
                or not isinstance(resume.checkpoint, bytes)
                or sha256(resume.checkpoint).hexdigest() != resume.checkpoint_sha256
            ):
                raise ValueError("Expected a matching, intact checkpoint receipt")
            session.engine.restore(resume.checkpoint)
        self._current: ResearchObservation | None = self._snapshot()
        if resume is not None and self._current != resume.after:
            raise ValueError("Restored state does not match checkpoint observation")

    def _snapshot(self, *, halted: bool = False, outcome: TerminalOutcome | None = None) -> ResearchObservation:
        context = self._session.context
        return ResearchObservation(
            identity=self._identity,
            tick=context.clock.tick_count,
            elapsed_s=context.clock.elapsed.total_seconds(),
            roster_counts=tuple((side, len(units)) for side, units in sorted(context.units_by_side.items())),
            halted=halted,
            outcome=outcome,
        )

    def observe(self) -> ResearchObservation:
        """Return the current decision binding or the last successful stop."""
        if self._current is None:
            raise RuntimeError("Control unavailable during or after a failed action")
        return self._current

    def execute(self, action: ControlAction, *, observed: ResearchObservation) -> ControlReceipt:
        """Apply one decision. An execution failure propagates and closes control."""
        before = self.observe()
        if before.halted or before.outcome is not None:
            raise RuntimeError("Research control has stopped")
        if observed is not before:
            raise ValueError("Stale or foreign observation")
        if not isinstance(action, ControlAction):
            raise TypeError("Expected a ControlAction")

        # Consume before entering the runtime: even a partially committed
        # strict failure must not allow a retry or a checkpoint.
        self._current = None
        outcome = None
        checkpoint = None
        digest = None
        if action is ControlAction.ADVANCE:
            if self._session.step():
                outcome = self._session.finalize().outcome
        elif action is ControlAction.CHECKPOINT:
            checkpoint = self._session.engine.checkpoint()
            digest = sha256(checkpoint).hexdigest()
        after = self._snapshot(halted=action is ControlAction.HALT, outcome=outcome)
        self._current = after
        return ControlReceipt(action, before, after, checkpoint, digest)
