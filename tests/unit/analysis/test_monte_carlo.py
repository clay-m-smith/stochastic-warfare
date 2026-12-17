"""Software contracts only: real one-tick caps and controlled receipt faults."""

from __future__ import annotations

import json
from concurrent.futures import CancelledError
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from stochastic_warfare.simulation.runtime import AnalysisVariant, PreparedScenario, SimulationRuntimeFactory
from stochastic_warfare.tools._run_helpers import (
    AnalysisBatchResult,
    AnalysisRunner,
    validate_serialized_batch_evidence,
)
from stochastic_warfare.tools.monte_carlo import run_monte_carlo


@pytest.fixture(scope="module")
def prepared() -> PreparedScenario:
    data = Path(__file__).resolve().parents[3] / "data"
    return SimulationRuntimeFactory().prepare(
        data / "scenarios/test_campaign/scenario.yaml", data, (AnalysisVariant(variant_id="base"),)
    )


@pytest.mark.parametrize(
    "seeds",
    [[], [1, 1], [1, -1], [1, True], [1, 2.0], [1, "2"], {0, 1}, "12", b"12", iter([1, 2])],
)
@pytest.mark.test_evidence("behavioral_oracle")
def test_rejects_entire_seed_request_before_running(prepared: PreparedScenario, seeds: object) -> None:
    with patch.object(AnalysisRunner, "run_variant") as run:
        with pytest.raises(ValueError, match="seeds"):
            run_monte_carlo(prepared, variant_id="base", seeds=seeds, max_ticks=1)  # type: ignore[arg-type]
        run.assert_not_called()


@pytest.mark.parametrize("limit", [True, 0, -1, 1.0])
@pytest.mark.test_evidence("behavioral_oracle")
def test_preflight_budget_and_variant(prepared: PreparedScenario, limit: int) -> None:
    with patch.object(AnalysisRunner, "run_variant") as run:
        with pytest.raises(ValueError, match="max_ticks"):
            run_monte_carlo(prepared, variant_id="base", seeds=[0], max_ticks=limit)
        with pytest.raises(ValueError, match="variant"):
            run_monte_carlo(prepared, variant_id="absent", seeds=[0], max_ticks=1)
        run.assert_not_called()


def test_production_caps_around_a_failed_seed(prepared: PreparedScenario, monkeypatch: pytest.MonkeyPatch) -> None:
    original = AnalysisRunner.run_variant
    calls = []

    def attempt(
        self: AnalysisRunner, variant_id: str, *, num_iterations: int, base_seed: int, max_ticks: int
    ) -> AnalysisBatchResult:
        calls.append((variant_id, num_iterations, base_seed, max_ticks))
        if base_seed == 4:
            raise RuntimeError("private diagnostic")
        return original(self, variant_id, num_iterations=num_iterations, base_seed=base_seed, max_ticks=max_ticks)

    monkeypatch.setattr(AnalysisRunner, "run_variant", attempt)
    seeds = [9, 4, 0]
    result = run_monte_carlo(prepared, variant_id="base", seeds=seeds, max_ticks=1)
    assert calls == [("base", 1, seed, 1) for seed in seeds]
    assert [item.seed for item in result.outcomes] == seeds
    assert (result.requested, result.completed, result.failed) == (3, 2, 1)
    assert (result.resolved, result.draws, result.censored) == (0, 0, 2)
    assert result.cutoff_fraction_of_completed == 1
    assert result.cutoff_fraction_of_requested == 2 / 3
    assert result.outcomes[1].status == "run_failed"
    assert result.outcomes[1].run is None
    assert "private diagnostic" not in json.dumps(asdict(result), allow_nan=False)
    for item in result.outcomes[::2]:
        assert item.right_censored and not item.natural_terminal and item.winner is None
        assert item.run is not None and item.run.seed == item.seed
        assert item.run.condition_type == "max_ticks" and item.run.ticks_executed == 1
        assert item.run.runtime_provenance.authoritative
    assert tuple(side.side for side in result.sides) == prepared.side_ids
    for side in result.sides:
        assert side.wins == 0 and side.resolved_win_fraction is None
        assert side.resolved_wilson_95 is None and side.requested_win_bounds == (0, 1)


def test_draw_denominator_and_invalid_receipts(prepared: PreparedScenario) -> None:
    # Synthetic terminal labels isolate the arithmetic from scenario behavior.
    batch = AnalysisRunner(prepared, ("ticks_executed",)).run_variant(
        "base", num_iterations=1, base_seed=0, max_ticks=1
    )
    side = prepared.side_ids[0]

    def receipt(seed: int, winner: str) -> AnalysisBatchResult:
        record = replace(batch.runs[0], seed=seed, condition_type="ceasefire", winning_side=winner)
        return replace(batch, base_seed=seed, seeds=(seed,), runs=(record,))

    drift = receipt(2, side)
    revision = "1" * 64 if batch.catalog_revision != "1" * 64 else "2" * 64
    provenance = replace(drift.runs[0].runtime_provenance, catalog_revision=revision)
    drift = replace(drift, catalog_revision=revision, runs=(replace(drift.runs[0], runtime_provenance=provenance),))
    partial = replace(receipt(3, side), runs=())
    with patch.object(AnalysisRunner, "run_variant", side_effect=[receipt(0, side), receipt(1, "draw"), drift, partial]):
        result = run_monte_carlo(prepared, variant_id="base", seeds=range(4), max_ticks=1)
    assert (result.resolved, result.draws, result.failed, result.censored) == (2, 1, 2, 0)
    assert [item.status for item in result.outcomes[2:]] == ["invalid_evidence"] * 2
    estimate = result.sides[0]
    assert estimate.wins == 1 and estimate.resolved_win_fraction == 0.5
    assert estimate.resolved_wilson_95 == pytest.approx((0.09453121, 0.90546879))
    assert estimate.requested_win_bounds == (0.25, 0.75)
    assert result.sides[1].resolved_wilson_95 == pytest.approx((0, 0.65761977))


def test_conflicting_duplicate_vector_cannot_collapse_to_a_valid_trial(prepared: PreparedScenario) -> None:
    batch = AnalysisRunner(prepared, ("ticks_executed",)).run_variant(
        "base", num_iterations=1, base_seed=0, max_ticks=1,
    )
    corrupted = replace(batch, metric_vectors=(("ticks_executed", (2.0,)), *batch.metric_vectors))
    with patch.object(AnalysisRunner, "run_variant", return_value=corrupted):
        result = run_monte_carlo(prepared, variant_id="base", seeds=[0], max_ticks=1)
    assert result.outcomes[0].status == "invalid_evidence"
    assert result.failed == 1 and result.completed == 0


def test_no_completed_trials(prepared: PreparedScenario) -> None:
    with patch.object(AnalysisRunner, "run_variant", side_effect=ValueError):
        result = run_monte_carlo(prepared, variant_id="base", seeds=[1], max_ticks=1)
    assert result.failed == result.requested == 1
    assert result.completed == result.censored == 0
    assert result.cutoff_fraction_of_completed is None
    assert result.cutoff_fraction_of_requested == 0


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit, CancelledError])
@pytest.mark.test_evidence("behavioral_oracle")
def test_control_interrupt_aborts(prepared: PreparedScenario, interrupt: type[BaseException]) -> None:
    with patch.object(AnalysisRunner, "run_variant", side_effect=interrupt) as run:
        with pytest.raises(interrupt):
            run_monte_carlo(prepared, variant_id="base", seeds=[1, 2], max_ticks=1)
        run.assert_called_once()


@pytest.mark.test_evidence("behavioral_oracle")
def test_legacy_max_ticks_provisional_leader_win_encoding_is_rejected_without_rewrite(
    prepared: PreparedScenario,
) -> None:
    side = prepared.side_ids[0]
    metric = f"win_{side}"
    batch = AnalysisRunner(prepared, ("ticks_executed", metric)).run_variant(
        "base", num_iterations=1, base_seed=0, max_ticks=1,
    )
    assert batch.runs[0].condition_type == "max_ticks"
    assert batch.metric_values(metric) == (0.0,)

    envelope = {
        "ordered_metrics": list(batch.ordered_metrics),
        "raw_metrics": {k: list(v) for k, v in batch.metrics_dict().items()},
        "statistics": batch.statistics_dict(),
        "provenance": batch.provenance_dict(),
    }
    envelope["provenance"]["runs"][0]["winning_side"] = side
    envelope["raw_metrics"][metric] = [1.0]
    envelope["statistics"][metric] = {
        "mean": 1.0,
        "median": 1.0,
        "std": 0.0,
        "min": 1.0,
        "max": 1.0,
        "p5": 1.0,
        "p95": 1.0,
        "n": 1,
    }
    original = json.dumps(envelope, sort_keys=True)
    with pytest.raises(ValueError, match="unsupported legacy max_ticks provisional-leader win encoding"):
        validate_serialized_batch_evidence(
            envelope,
            num_iterations=1,
            completed_iterations=1,
            base_seed=0,
            max_ticks=1,
        )
    assert json.dumps(envelope, sort_keys=True) == original
