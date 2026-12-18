"""Read-only design checks; no backtest execution or artifact publication."""

from hashlib import sha256
import json
import sys
from types import SimpleNamespace

import pytest

from scripts import run_historical_backtest as cli
from stochastic_warfare.simulation.scenario import load_campaign_scenario_config
from stochastic_warfare.validation.historical_backtest.common import canonical_sha256
from stochastic_warfare.validation.historical_backtest.studies import SeedInterval
from stochastic_warfare.validation.study_design import validate_development_seeds


@pytest.mark.parametrize("seeds", [(True,), (-1,), (1.0,), ("1",), (1, 1), (4,), (5,), (6,)])
def test_development_seeds_reject_invalid_duplicate_and_held_out(seeds):
    with pytest.raises(ValueError):
        validate_development_seeds(SeedInterval(first=4, last=6), seeds)


@pytest.fixture(autouse=True)
def forbid_study_execution(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("preflight must not start a study or touch artifact output")

    for name in ("_artifact_output", "SimulationRuntimeFactory", "HistoricalBacktestRunner", "write_historical_artifact"):
        monkeypatch.setattr(cli, name, forbidden)


@pytest.mark.test_evidence("behavioral_oracle")
def test_preflight_reports_loaded_design_without_execution(monkeypatch, capsys):
    plan = cli.HistoricalStudyLoader(cli.ROOT).load(cli.DEFAULT_PLAN)
    held_out = plan.held_out_seed_interval
    proposal = held_out.last + 1
    argv = ["study", "--preflight", "--development-seed", str(proposal), "--development-seed", "0"]
    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 0
    first = capsys.readouterr().out
    assert cli.main() == 0
    assert capsys.readouterr().out == first
    report = json.loads(first)
    assert not {"status", "promotion_eligible", "artifact", "evaluation"} & report.keys()
    assert [claim["claim_id"] for claim in report["claim_bindings"]] == list(plan.claim_ids)
    assert report["plan_sha256"] == plan.plan_sha256
    assert report["source_declarations_sha256"] == canonical_sha256(plan.sources)
    assert report["held_out_seed_interval"] == held_out.model_dump()
    assert report["training_seed_intervals"] == [s.model_dump() for s in plan.lineage.training_seed_intervals]
    assert report["diagnostic_seed_intervals"] == [s.model_dump() for s in plan.lineage.diagnostic_seed_intervals]
    assert report["proposed_development_seeds"] == [proposal, 0]
    assert report["warnings"] == ["validation_source_reused", "plan_not_immutably_predeclared"]
    assert report["observation_boundary_s"] == plan.observation_boundary_s
    assert report["maximum_ticks"] == plan.maximum_ticks
    scenario = cli.ROOT / plan.scenario_path
    config = load_campaign_scenario_config(scenario)
    assert report["scenario_sha256"] == sha256(scenario.read_bytes()).hexdigest()
    assert report["scenario_duration_s"] == config.duration_hours * 3600
    sparse = config.calibration_overrides.to_sparse_patch(mode="json")
    assert report["authored_calibration"] == {"keys": sorted(sparse), "sha256": canonical_sha256(sparse)}

    monkeypatch.setattr(sys, "argv", ["study", "--preflight", "--development-seed", str(held_out.first)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "held-out" in capsys.readouterr().err


def test_preflight_refuses_claims_from_a_different_scenario(monkeypatch, capsys):
    real_load = cli.HistoricalStudyLoader.load
    plan = cli.HistoricalStudyLoader(cli.ROOT).load(cli.DEFAULT_PLAN)
    unrelated = plan.model_copy(update={"claim_ids": ("scenario.agincourt.documented_outcomes",)})
    default_plan_resolved = cli.DEFAULT_PLAN.resolve()

    def _patched_load(self, path):
        if path.resolve() == default_plan_resolved:
            return unrelated
        return real_load(self, path)

    monkeypatch.setattr(cli.HistoricalStudyLoader, "load", _patched_load)
    monkeypatch.setattr(sys, "argv", ["study", "--preflight"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "do not bind" in output.err and not output.out


def test_unknown_lineage_warns_without_inventing_proposed_seeds(monkeypatch, capsys):
    real_load = cli.HistoricalStudyLoader.load
    plan = cli.HistoricalStudyLoader(cli.ROOT).load(cli.DEFAULT_PLAN)
    payload = plan.model_dump(mode="json")
    payload["lineage"]["validation_source_relationship"] = "unknown"
    for use in payload["lineage"]["source_uses"]:
        use["usage"] = "unknown"
    unknown = type(plan).model_validate(payload)
    default_plan_resolved = cli.DEFAULT_PLAN.resolve()

    def _patched_load(self, path):
        if path.resolve() == default_plan_resolved:
            return unknown
        return real_load(self, path)

    monkeypatch.setattr(cli.HistoricalStudyLoader, "load", _patched_load)
    monkeypatch.setattr(sys, "argv", ["study", "--preflight"])
    assert cli.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["warnings"] == ["validation_source_lineage_unknown", "plan_not_immutably_predeclared"]
    assert report["proposed_development_seeds"] == []


@pytest.mark.parametrize("args", [["--development-seed", "0"], ["--preflight", "--output", "unused.json"]])
def test_preflight_options_cannot_change_an_execution(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["study", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_completed_summary_counts_terminal_receipts_once_per_run():
    runs = [
        SimpleNamespace(terminal_outcome=SimpleNamespace(right_censored=censored, natural_terminal=not censored))
        for censored in (True, False, True)
    ]
    summary = cli._completed_summary(
        SimpleNamespace(
            status="FAIL",
            artifact_sha256="a" * 64,
            execution=SimpleNamespace(runs=runs),
            evaluation=SimpleNamespace(joint_successes=0, lower_confidence_bound=0.0),
            eligibility=SimpleNamespace(promotion_eligible=False, reason_codes=("study_failed", "dirty_revision")),
        ),
        cli.DEFAULT_OUTPUT,
    )
    assert summary["right_censored_runs"] == 2
    assert summary["natural_terminal_runs"] == 1
    assert summary["promotion_reason_codes"] == ("study_failed", "dirty_revision")
