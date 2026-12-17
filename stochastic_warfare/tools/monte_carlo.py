"""Sequential, explicit-seed production runs, not historical validation.

Each side's marginal Wilson interval assumes independent, identically sampled
seed trials conditional on natural resolution. Distinct seeds do not guarantee
that sampling design. Informative cutoffs or failures can change the resolved
mix; the interval does not cover that uncertainty or model error. Identification
bounds instead assign every unknown requested outcome first against, then to,
the side. These finite-request bounds are not confidence intervals.
"""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import CancelledError
from dataclasses import dataclass
from math import sqrt
from statistics import NormalDist

from stochastic_warfare.simulation.runtime import EraProvenance, PreparedScenario
from stochastic_warfare.simulation.terminal import classify_terminal
from stochastic_warfare.tools._run_helpers import (
    AnalysisBatchResult,
    AnalysisRunner,
    AnalysisRunRecord,
    validate_serialized_batch_evidence,
)


@dataclass(frozen=True)
class SeedDisposition:
    """On failure only a fixed status is retained, never exception text."""

    seed: int
    status: str
    run: AnalysisRunRecord | None = None
    right_censored: bool = False
    natural_terminal: bool = False
    winner: str | None = None
    leader_at_cutoff: str | None = None


@dataclass(frozen=True)
class SideEstimate:
    side: str
    wins: int
    resolved_win_fraction: float | None
    resolved_wilson_95: tuple[float, float] | None
    requested_win_bounds: tuple[float, float]


@dataclass(frozen=True)
class MonteCarloResult:
    variant_id: str
    source_fingerprint: str
    config_fingerprint: str
    max_ticks: int
    outcomes: tuple[SeedDisposition, ...]
    requested: int
    completed: int
    resolved: int
    draws: int
    censored: int
    failed: int
    cutoff_fraction_of_completed: float | None
    cutoff_fraction_of_requested: float
    sides: tuple[SideEstimate, ...]


def _estimate(side: str, wins: int, resolved: int, requested: int) -> SideEstimate:
    # E. B. Wilson (1927), JASA 22:209–212, doi:10.1080/01621459.1927.10502953.
    bounds = (wins / requested, (wins + requested - resolved) / requested)
    if not resolved:
        return SideEstimate(side, wins, None, None, bounds)
    p = wins / resolved
    z = NormalDist().inv_cdf(0.975)
    scale = 1 + z**2 / resolved
    center = (p + z**2 / (2 * resolved)) / scale
    half = z * sqrt((p * (1 - p) + z**2 / (4 * resolved)) / resolved) / scale
    interval = (0.0 if not wins else center - half, 1.0 if wins == resolved else center + half)
    return SideEstimate(side, wins, p, interval, bounds)


def _validate_batch(
    batch: AnalysisBatchResult,
    prepared: PreparedScenario,
    variant_id: str,
    seed: int,
    max_ticks: int,
    first: AnalysisBatchResult | None,
) -> AnalysisRunRecord:
    """Check one strict receipt, then pin static identity across singleton calls."""
    # Dictionary conversion would silently keep only the last duplicate.
    if tuple(name for name, _ in batch.metric_vectors) != batch.ordered_metrics:
        raise ValueError("Metric vectors do not match the ordered declarations")
    (run,) = batch.runs
    variant = prepared.variant(variant_id)
    validate_serialized_batch_evidence(
        {
            "ordered_metrics": batch.ordered_metrics,
            "raw_metrics": batch.metrics_dict(),
            "statistics": batch.statistics_dict(),
            "provenance": batch.provenance_dict(),
        },
        num_iterations=1,
        completed_iterations=len(batch.runs),
        base_seed=seed,
        max_ticks=max_ticks,
    )
    era = variant.era_runtime_contract
    if (
        batch.variant_id != variant_id
        or batch.ordered_metrics != ("ticks_executed",)
        or batch.source_fingerprint != prepared.source_fingerprint
        or batch.config_fingerprint != variant.config_fingerprint
        or batch.scenario_path != str(prepared.scenario_path)
        or batch.data_root != str(prepared.data_root)
        or batch.authored_roster != prepared.authored_roster
        or batch.code_revision != prepared.code_revision
        or batch.data_revision != prepared.data_revision
        or batch.data_file_count != prepared.data_file_count
        or not run.runtime_provenance.authoritative
        or run.runtime_provenance.era_provenance
        != EraProvenance(prepared.authored_registry_id, era.selected_registry_id, era.era)
        or (run.condition_type == "max_ticks" and run.ticks_executed != max_ticks)
    ):
        raise ValueError("Batch does not match preparation or request")
    if first is not None and (
        batch.catalog_revision != first.catalog_revision
        or batch.doctrine_catalog_fingerprint != first.doctrine_catalog_fingerprint
        or batch.loaded_roster_loadout_fingerprint != first.loaded_roster_loadout_fingerprint
        or batch.initial_unit_assignments != first.initial_unit_assignments
    ):
        raise ValueError("Static provenance changed between seeds")
    return run


def run_monte_carlo(
    prepared: PreparedScenario,
    *,
    variant_id: str,
    seeds: Sequence[int],
    max_ticks: int,
) -> MonteCarloResult:
    """Attempt each requested seed once, in order, with a fresh strict session.

    Resolved counts include natural draws. Cutoffs and failed attempts are
    unknowns, never draws, losses, or wins for a provisional leader.
    """
    if not isinstance(prepared, PreparedScenario):
        raise TypeError("prepared must be a PreparedScenario")
    variant = prepared.variant(variant_id)
    if type(max_ticks) is not int or max_ticks <= 0:
        raise ValueError("max_ticks must be a positive strict integer")
    if not isinstance(seeds, Sequence) or isinstance(seeds, (str, bytes, bytearray, memoryview)):
        raise ValueError("seeds must be an ordered sequence of integers")
    ordered = tuple(seeds)
    if not ordered or any(type(seed) is not int or seed < 0 for seed in ordered):
        raise ValueError("seeds must be nonempty and contain only nonnegative strict integers")
    if len(set(ordered)) != len(ordered):
        raise ValueError("seeds must be unique")

    runner = AnalysisRunner(prepared, ("ticks_executed",))
    first = None
    outcomes: list[SeedDisposition] = []
    for seed in ordered:
        failure = "run_failed"
        try:
            batch = runner.run_variant(variant_id, num_iterations=1, base_seed=seed, max_ticks=max_ticks)
            failure = "invalid_evidence"
            run = _validate_batch(batch, prepared, variant_id, seed, max_ticks, first)
            terminal = classify_terminal(run.condition_type, run.winning_side)
        except CancelledError:
            raise
        except Exception:
            outcomes.append(SeedDisposition(seed, failure))
            continue
        if first is None:
            first = batch
        outcomes.append(
            SeedDisposition(
                seed,
                terminal.status,
                run,
                terminal.right_censored,
                terminal.natural_terminal,
                terminal.winner,
                terminal.leader_at_cutoff,
            ),
        )

    requested = len(ordered)
    completed = sum(item.run is not None for item in outcomes)
    censored = sum(item.right_censored for item in outcomes)
    resolved = sum(item.natural_terminal for item in outcomes)
    sides = tuple(
        _estimate(
            side,
            sum(item.natural_terminal and item.winner == side for item in outcomes),
            resolved,
            requested,
        )
        for side in prepared.side_ids
    )
    return MonteCarloResult(
        variant_id=variant_id,
        source_fingerprint=prepared.source_fingerprint,
        config_fingerprint=variant.config_fingerprint,
        max_ticks=max_ticks,
        outcomes=tuple(outcomes),
        requested=requested,
        completed=completed,
        resolved=resolved,
        draws=resolved - sum(side.wins for side in sides),
        censored=censored,
        failed=requested - completed,
        cutoff_fraction_of_completed=censored / completed if completed else None,
        cutoff_fraction_of_requested=censored / requested,
        sides=sides,
    )
