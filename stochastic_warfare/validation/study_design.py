"""Read-only descriptions of strictly loaded studies, not execution evidence."""

from __future__ import annotations

from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path

from stochastic_warfare.core.strict_yaml import load_campaign_yaml
from stochastic_warfare.simulation.scenario import parse_campaign_scenario_config
from stochastic_warfare.validation.historical_backtest import ClaimBinding, HistoricalStudyPlan
from stochastic_warfare.validation.historical_backtest.artifacts import validate_claim_bindings
from stochastic_warfare.validation.historical_backtest.common import canonical_sha256, resolve_repository_path
from stochastic_warfare.validation.historical_backtest.studies import SeedInterval


def validate_development_seeds(held_out: SeedInterval, proposed: Sequence[int]) -> tuple[int, ...]:
    """Preserve proposal order without expanding intervals or inferring prior use."""
    seeds = tuple(proposed)
    seen: set[int] = set()
    for seed in seeds:
        if type(seed) is not int or seed < 0:
            raise ValueError("development seeds must be non-negative strict integers")
        if seed in seen:
            raise ValueError(f"duplicate development seed: {seed}")
        if held_out.first <= seed <= held_out.last:
            raise ValueError(f"development seed {seed} overlaps the held-out interval")
        seen.add(seed)
    return seeds


def study_design_preflight(
    repository_root: Path,
    plan: HistoricalStudyPlan,
    *,
    ledger_sha256: str,
    claim_bindings: tuple[ClaimBinding, ...],
    development_seeds: Sequence[int] = (),
) -> dict[str, object]:
    """Describe declarations and the authored scenario, never a runtime verdict."""
    validate_claim_bindings(plan, claim_bindings)
    proposed = validate_development_seeds(plan.held_out_seed_interval, development_seeds)
    # Bind the digest and sparse inventory to the same bytes using the factory's parsers.
    scenario = resolve_repository_path(repository_root, plan.scenario_path, field_name="scenario_path")
    source = scenario.read_bytes()
    config = parse_campaign_scenario_config(load_campaign_yaml(source.decode("utf-8")))
    sparse = config.calibration_overrides.to_sparse_patch(mode="json")
    lineage = plan.lineage
    usages = {use.source_id: use.usage for use in lineage.source_uses}
    warnings = []
    # An unknown source can coexist with explicitly disclosed reuse.
    if {"scenario_metadata_authoring", "scenario_calibration"}.intersection(usages.values()):
        warnings.append("validation_source_reused")
    if "unknown" in usages.values():
        warnings.append("validation_source_lineage_unknown")
    if plan.predeclaration_receipt is None:
        warnings.append("plan_not_immutably_predeclared")

    return {
        "mode": "preflight",
        "study_id": plan.study_id,
        "plan_sha256": plan.plan_sha256,
        "ledger_sha256": ledger_sha256,
        "claim_bindings": [binding.model_dump(mode="json") for binding in claim_bindings],
        "source_declarations_sha256": canonical_sha256(plan.sources),
        "validation_source_relationship": lineage.validation_source_relationship.value,
        "source_uses": usages,
        "predeclaration_revision": plan.artifact_policy.predeclaration_revision,
        "warnings": warnings,
        "seed_scope": "Declared intervals only; previous exposure is not audited.",
        "training_seed_intervals": [item.model_dump() for item in lineage.training_seed_intervals],
        "diagnostic_seed_intervals": [item.model_dump() for item in lineage.diagnostic_seed_intervals],
        "held_out_seed_interval": plan.held_out_seed_interval.model_dump(),
        "proposed_development_seeds": proposed,
        "scenario_path": plan.scenario_path,
        "scenario_sha256": sha256(source).hexdigest(),
        "scenario_duration_s": config.duration_hours * 3600,
        "observation_boundary_s": plan.observation_boundary_s,
        "maximum_ticks": plan.maximum_ticks,
        "cutoff_only_terminal": "right_censored",
        "authored_calibration": {"keys": sorted(sparse), "sha256": canonical_sha256(sparse)},
    }
