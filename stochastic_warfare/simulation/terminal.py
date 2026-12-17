"""Interpret a terminal observation without rewriting its original receipt."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from stochastic_warfare.simulation.victory import VictoryResult


@dataclass(frozen=True, slots=True)
class TerminalOutcome:
    status: str
    winner: str | None
    natural_terminal: bool
    right_censored: bool
    leader_at_cutoff: str | None


def time_expired_message(elapsed_s: float, limit_s: float) -> str:
    """Canonical declaration for an authored time limit, not the fallback horizon."""
    return f"Campaign duration {elapsed_s:.0f}s >= limit {limit_s:.0f}s"


def classify_terminal(condition_type: str, winning_side: str) -> TerminalOutcome:
    """A last-tick natural result is not a cutoff; the cause, not tick, decides."""
    if not condition_type or not winning_side:
        raise ValueError("Incomplete terminal observation")
    side = None if winning_side == "draw" else winning_side
    if condition_type == "max_ticks":
        return TerminalOutcome("censored", None, False, True, side)
    return TerminalOutcome("decisive" if side else "draw", side, True, False, None)


def terminal_summary(result: VictoryResult) -> dict[str, Any]:
    """Preserve raw ``winning_side`` for replay; only ``winner`` resolves a win."""
    if not result.game_over:
        raise ValueError("Cannot summarize a nonterminal observation")
    outcome = classify_terminal(result.condition_type, result.winning_side)
    summary = asdict(result) | asdict(outcome)
    if outcome.right_censored:
        summary["message"] = "Tick limit reached before a natural outcome was observed."
    return summary
