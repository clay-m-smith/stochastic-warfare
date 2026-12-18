"""Fail-closed build-time issuance and no-Git runtime verification tests for REM-048."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

import stochastic_warfare.simulation.runtime as runtime_module
from stochastic_warfare.application_paths import (
    catalog_manifest_digest,
    catalog_resource_manifest,
)
from stochastic_warfare.build_identity import (
    APPLICATION_TREE_LAYOUT,
    PYTHON_DISTRIBUTION_LAYOUT,
    application_source_manifest_sha256,
    write_build_identity,
)
from stochastic_warfare.build_source import (
    SDIST_ATTESTATION_FILENAME,
    emit_wheel_attestation_from_sdist,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    SimulationRuntimeFactory,
)
from stochastic_warfare.validation.historical_backtest.artifacts import (
    ClaimBinding,
    create_completed_artifact,
    write_historical_artifact,
)
from stochastic_warfare.validation.historical_backtest.claims import (
    ClaimDisposition,
    HistoricalClaimLedgerLoader,
    scan_historical_claim_sources,
)
from stochastic_warfare.validation.historical_backtest.common import canonical_sha256
from stochastic_warfare.validation.historical_backtest.packaged_attestation import (
    ATTESTATION_RECEIPT_RELATIVE_PATH,
    PACKAGED_EVIDENCE_RELATIVE_DIR,
    issue_packaged_evidence_attestation,
    parse_attestation_receipt,
    verify_packaged_distribution,
)
from stochastic_warfare.validation.historical_backtest.runner import (
    HistoricalBacktestRunner,
)
from stochastic_warfare.validation.historical_backtest.studies import (
    HistoricalMetricPlan,
    HistoricalStudyLoader,
)
from tests.catalog_fixture_support import copy_public_catalog

ROOT = Path(__file__).resolve().parents[3]
SCENARIO_RELATIVE = "data/eras/ancient_medieval/scenarios/agincourt/scenario.yaml"
PLAN_RELATIVE = "data/validation/historical_studies/packaged_attestation_fixture.yaml"
LEDGER_RELATIVE = "data/validation/historical_claims.yaml"
ARTIFACT_RELATIVE = "data/validation/packaged_evidence/packaged_attestation_fixture.json"
CLAIM_ID = "scenario.agincourt.packaged-attestation-fixture"
STUDY_ID = "agincourt.phase135.packaged-attestation-fixture.v1"
GATING_METRICS = (
    "english_active_entities_after_one_tick",
    "french_active_entities_after_one_tick",
)
EVENT_SCOPE = "One exact production tactical tick from scenario start."
INTENDED_USE = (
    "Verify Phase 135 packaged historical-evidence attestation across "
    "application-tree, wheel, and sdist boundaries."
)
FIXED_TIME = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return completed.stdout.strip()


def _commit(repo: Path, message: str, *, timestamp: str) -> str:
    _git(repo, "add", "--all")
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        },
    )
    _git(repo, "commit", "--quiet", "-m", message, env=env)
    return _git(repo, "rev-parse", "HEAD")


def _write_yaml(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def _plan_payload(*, predeclaration_revision: str | None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "study_id": STUDY_ID,
        "plan_repository_path": PLAN_RELATIVE,
        "claim_ids": [CLAIM_ID],
        "scenario_path": SCENARIO_RELATIVE,
        "data_root": "data",
        "intended_use": INTENDED_USE,
        "limitations": [
            "This one-tick integration fixture tests packaged attestation plumbing only.",
        ],
        "sources": [
            {
                "source_id": "packaged_attestation_fixture_source",
                "url": "https://example.invalid/phase135-packaged-attestation-fixture",
                "citation": "Phase 135 packaged attestation test fixture.",
                "quality": "tertiary",
                "locator": "Fixture documented_outcomes block in copied Agincourt scenario.",
                "accessed_on": "2026-09-01",
                "supported_assertion": (
                    "Copied Agincourt initial English and French entity counts remain "
                    "within initial bounds after one tactical tick."
                ),
                "conflict_notes": [
                    "Fixture source supports packaging integrity tests only.",
                ],
            },
        ],
        "lineage": {
            "validation_source_relationship": "independent",
            "source_uses": [
                {
                    "source_id": "packaged_attestation_fixture_source",
                    "usage": "diagnostic_only",
                    "details": "Fixture source is not used to tune production parameters.",
                },
            ],
            "training_seed_intervals": [],
            "diagnostic_seed_intervals": [],
            "notes": ["Fixture has no training or diagnostic seed lineage."],
        },
        "held_out_seed_interval": {"first": 35100, "last": 35100},
        "observation_boundary_s": 5.0,
        "maximum_ticks": 1,
        "analysis": {
            "variant_id": "phase135_packaged_attestation_fixture",
            "calibration_patch": {},
        },
        "acceptance_policy": {
            "confidence": 0.95,
            "minimum_joint_coverage": 0.01,
        },
        "gating_metrics": [
            {
                "metric_id": GATING_METRICS[0],
                "name": "English entities active after one tactical tick",
                "source_ids": ["packaged_attestation_fixture_source"],
                "source_range": {"minimum": 0.0, "maximum": 5.0},
                "source_unit": "entity_count",
                "source_event_boundary": EVENT_SCOPE,
                "range_rationale": "Exact initial English roster count is five entities.",
                "extractor": {
                    "extractor_id": "terminal_side_active_count.v1",
                    "event_boundary": "source_synchronous_cutoff",
                    "side": "english",
                    "statuses": ["ACTIVE"],
                    "included_unit_types": ["english_longbowman", "viking_huscarl"],
                    "roster_scope": "initial_only",
                    "runtime_unit": "entity_count",
                    "conversion": {"scale": 1.0, "offset": 0.0},
                },
            },
            {
                "metric_id": GATING_METRICS[1],
                "name": "French entities active after one tactical tick",
                "source_ids": ["packaged_attestation_fixture_source"],
                "source_range": {"minimum": 0.0, "maximum": 4.0},
                "source_unit": "entity_count",
                "source_event_boundary": EVENT_SCOPE,
                "range_rationale": "Exact initial French roster count is four entities.",
                "extractor": {
                    "extractor_id": "terminal_side_active_count.v1",
                    "event_boundary": "source_synchronous_cutoff",
                    "side": "french",
                    "statuses": ["ACTIVE"],
                    "included_unit_types": ["norman_knight_conroi", "viking_huscarl"],
                    "roster_scope": "initial_only",
                    "runtime_unit": "entity_count",
                    "conversion": {"scale": 1.0, "offset": 0.0},
                },
            },
        ],
        "diagnostic_metrics": [],
        "artifact_policy": {
            "clean_revision_required_for_promotion": True,
            "immutable_predeclaration_required_for_promotion": True,
            "predeclaration_revision": predeclaration_revision,
        },
    }


def _documented_outcomes(plan_payload: dict[str, Any]) -> list[dict[str, Any]]:
    values = (5.0, 4.0)
    outcomes: list[dict[str, Any]] = []
    for claim_metric, study_metric, value in zip(
        GATING_METRICS,
        plan_payload["gating_metrics"],
        values,
        strict=True,
    ):
        metric_contract = HistoricalMetricPlan.model_validate(study_metric)
        outcomes.append(
            {
                "name": claim_metric,
                "value": value,
                "tolerance_factor": 1.0,
                "unit": metric_contract.source_unit,
                "source": "Phase 135 packaged attestation test fixture.",
                "source_quality": 2,
                "notes": "Test-only typed claim contract for packaged attestation verification.",
                "production_validation_metric": metric_contract.model_dump(mode="json"),
            },
        )
    return outcomes


def _claim_content_sha256(outcomes: list[dict[str, Any]]) -> str:
    return canonical_sha256(
        {
            "kind": "yaml_path",
            "segments": ["documented_outcomes"],
            "content": outcomes,
        },
    )


def _ledger_payload(
    repository: Path,
    *,
    content_sha256: str,
    accepted_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_accepted = accepted_evidence is not None
    claim: dict[str, Any] = {
        "claim_id": CLAIM_ID,
        "repository_path": SCENARIO_RELATIVE,
        "scenario_path": SCENARIO_RELATIVE,
        "surface": "scenario_documented_outcomes",
        "locator": {
            "kind": "yaml_path",
            "segments": ["documented_outcomes"],
        },
        "content_sha256": content_sha256,
        "disposition": "production_validated" if is_accepted else "unsupported",
        "metric_scope": list(GATING_METRICS),
        "reason_codes": ["explicit_acceptance"] if is_accepted else ["acceptance_pending"],
        "limitation": "Integration evidence only; tests packaged attestation verification.",
        "current_engine_regression_evidence": False,
        "accepted_evidence": accepted_evidence,
    }
    claims_by_path = {SCENARIO_RELATIVE: CLAIM_ID}
    candidate_groups: dict[tuple[str, str], list[Any]] = {}
    for candidate in scan_historical_claim_sources(repository):
        candidate_payload = candidate.model_dump(mode="json")
        identity = (
            candidate.source_kind.value,
            canonical_sha256(candidate_payload["matches"]),
        )
        candidate_groups.setdefault(identity, []).append(candidate)
    reviews: list[dict[str, Any]] = []
    for candidates in candidate_groups.values():
        review = candidates[0].model_dump(mode="json")
        review.pop("repository_path")
        review["source_occurrences"] = len(candidates)
        claim_ids = sorted(
            claim_id
            for candidate in candidates
            if (claim_id := claims_by_path.get(candidate.repository_path)) is not None
        )
        review["claim_ids"] = claim_ids
        review["exclusion"] = (
            {
                "reason_code": "military_historical_fact",
                "rationale": "Fixture repository non-claim source.",
            }
            if not claim_ids
            else None
        )
        reviews.append(review)
    reviews.sort(
        key=lambda item: (
            item["source_kind"],
            canonical_sha256(item["matches"]),
        ),
    )
    payload: dict[str, Any] = {
        "schema_version": 2,
        "ledger_id": "phase135.packaged-attestation-fixture.v2",
        "claim_source_scanner_version": 3,
        "claim_source_reviews": reviews,
        "claims": [claim],
    }
    payload["ledger_sha256"] = canonical_sha256(payload)
    return payload


def _stage_tree(repo: Path, destination: Path, *, layout: str) -> Path:
    ignored = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "_build_identity.json", "_claim_provenance.json")
    destination.mkdir(parents=True)
    shutil.copytree(repo / "stochastic_warfare", destination / "stochastic_warfare", ignore=ignored, copy_function=shutil.copy2)
    shutil.copytree(repo / "api", destination / "api", ignore=ignored, copy_function=shutil.copy2)
    if layout == APPLICATION_TREE_LAYOUT:
        shutil.copy2(repo / "pyproject.toml", destination / "pyproject.toml")
        shutil.copy2(repo / "uv.lock", destination / "uv.lock")
        data_dst = destination / "data"
    else:
        data_dst = destination / "stochastic_warfare/resources/data"
    copy_public_catalog(repo / "data", data_dst)
    src_evidence = repo / PACKAGED_EVIDENCE_RELATIVE_DIR
    if src_evidence.exists():
        shutil.copytree(
            src_evidence,
            data_dst / "validation/packaged_evidence",
            copy_function=shutil.copy2,
        )
    return destination


def _reseal_identity(package_root: Path, commit: str, *, layout: str = APPLICATION_TREE_LAYOUT) -> None:
    identity_path = package_root / "stochastic_warfare/_build_identity.json"
    if identity_path.exists() or identity_path.is_symlink():
        identity_path.unlink()
    write_build_identity(package_root, commit, artifact_layout=layout)


@pytest.fixture(scope="module")
def accepted_repo(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("rem048-accepted-repo")
    repo = root / "repo"
    repo.mkdir()
    ignored = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "_build_identity.json", "_claim_provenance.json")
    copy_public_catalog(ROOT / "data", repo / "data")
    shutil.copytree(ROOT / "stochastic_warfare", repo / "stochastic_warfare", ignore=ignored, copy_function=shutil.copy2)
    shutil.copytree(ROOT / "api", repo / "api", ignore=ignored, copy_function=shutil.copy2)
    script = repo / "scripts/run_historical_backtest.py"
    script.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/run_historical_backtest.py", script)
    shutil.copy2(ROOT / "pyproject.toml", repo / "pyproject.toml")
    shutil.copy2(ROOT / "uv.lock", repo / "uv.lock")

    plan_base = _plan_payload(predeclaration_revision=None)
    outcomes = _documented_outcomes(plan_base)

    # Strip unrelated scenario documented_outcomes so the fixture ledger stays minimal.
    for scenario_path in sorted((repo / "data").rglob("scenario.yaml")):
        relative = scenario_path.relative_to(repo).as_posix()
        payload = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        if relative == SCENARIO_RELATIVE:
            payload["documented_outcomes"] = outcomes
            scenario_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        elif isinstance(payload, dict) and payload.pop("documented_outcomes", None) is not None:
            scenario_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    content_sha256 = _claim_content_sha256(outcomes)

    _write_yaml(repo / PLAN_RELATIVE, plan_base)
    _write_yaml(repo / LEDGER_RELATIVE, _ledger_payload(repo, content_sha256=content_sha256))

    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "REM-048 Test")
    _git(repo, "config", "user.email", "rem048-test@example.invalid")
    predecl_rev = _commit(repo, "Predeclare fixture study", timestamp="2026-09-01T11:00:00Z")

    _write_yaml(repo / PLAN_RELATIVE, _plan_payload(predeclaration_revision=predecl_rev))
    exec_rev = _commit(repo, "Bind predeclaration revision", timestamp="2026-09-01T11:05:00Z")

    original_runtime_file = runtime_module.__file__
    runtime_module.__file__ = str(repo / "stochastic_warfare/simulation/runtime.py")
    try:
        execution_ledger = HistoricalClaimLedgerLoader(repo).load(repo / LEDGER_RELATIVE)
        plan = HistoricalStudyLoader(repo).load(repo / PLAN_RELATIVE)
        prepared = SimulationRuntimeFactory().prepare(
            repo / plan.scenario_path,
            repo / plan.data_root,
            (
                AnalysisVariant(
                    variant_id=plan.analysis.variant_id,
                    calibration_patch=plan.analysis.calibration_patch,
                ),
            ),
        )
        result = HistoricalBacktestRunner(prepared, plan).run()
    finally:
        runtime_module.__file__ = original_runtime_file

    assert result.eligibility.promotion_eligible is True
    assert result.status == "PASS"
    artifact = create_completed_artifact(
        plan=plan,
        result=result,
        execution_ledger_path=LEDGER_RELATIVE,
        execution_ledger_sha256=execution_ledger.ledger_sha256,
        claim_bindings=tuple(
            ClaimBinding(
                claim_id=execution_claim.claim_id,
                repository_path=execution_claim.repository_path,
                content_sha256=execution_claim.content_sha256,
            )
            for execution_claim in (execution_ledger.claim_by_id(claim_id) for claim_id in plan.claim_ids)
        ),
        now=FIXED_TIME,
    )
    write_historical_artifact(repo / ARTIFACT_RELATIVE, artifact)
    accepted_evidence = {
        "study_id": STUDY_ID,
        "artifact_path": ARTIFACT_RELATIVE,
        "artifact_sha256": artifact.artifact_sha256,
        "metric_bindings": [
            {"claim_metric": metric, "study_metric_id": metric}
            for metric in GATING_METRICS
        ],
    }
    _write_yaml(
        repo / LEDGER_RELATIVE,
        _ledger_payload(repo, content_sha256=content_sha256, accepted_evidence=accepted_evidence),
    )
    accept_rev = _commit(repo, "Accept packaged evidence fixture", timestamp="2026-09-01T12:00:00Z")

    # Sanity-check full Git verification on the fixture repository itself.
    runtime_module.__file__ = str(repo / "stochastic_warfare/simulation/runtime.py")
    try:
        checkout_ledger, checkout_audit = HistoricalClaimLedgerLoader(repo).load_with_audit(repo / LEDGER_RELATIVE)
    finally:
        runtime_module.__file__ = original_runtime_file
    assert checkout_audit.production_validated_claims == 1

    # Also prepare a second valid sibling commit (touching a non-code file) to test foreign receipts.
    sibling_repo = root / "sibling-repo"
    shutil.copytree(repo, sibling_repo, copy_function=shutil.copy2)
    (sibling_repo / "README.md").write_text("# Sibling build commit\n", encoding="utf-8")
    foreign_rev = _commit(sibling_repo, "Foreign commit", timestamp="2026-09-01T13:00:00Z")

    # Pre-issue one canonical attested application-tree and one foreign attested tree
    # so the parametrized tamper matrix executes quickly by copying sealed trees.
    attested_app = _stage_tree(repo, root / "attested-app", layout=APPLICATION_TREE_LAYOUT)
    runtime_module.__file__ = str(repo / "stochastic_warfare/simulation/runtime.py")
    try:
        issue_packaged_evidence_attestation(
            repo,
            attested_app,
            expected_commit=accept_rev,
            artifact_layout=APPLICATION_TREE_LAYOUT,
        )
    finally:
        runtime_module.__file__ = original_runtime_file

    foreign_app = _stage_tree(sibling_repo, root / "foreign-app", layout=APPLICATION_TREE_LAYOUT)
    runtime_module.__file__ = str(sibling_repo / "stochastic_warfare/simulation/runtime.py")
    try:
        issue_packaged_evidence_attestation(
            sibling_repo,
            foreign_app,
            expected_commit=foreign_rev,
            artifact_layout=APPLICATION_TREE_LAYOUT,
        )
    finally:
        runtime_module.__file__ = original_runtime_file

    return {
        "repo": repo,
        "accept_rev": accept_rev,
        "exec_rev": exec_rev,
        "predecl_rev": predecl_rev,
        "checkout_summary": checkout_ledger.scenario_summary(SCENARIO_RELATIVE),
        "sibling_repo": sibling_repo,
        "foreign_rev": foreign_rev,
        "attested_app": attested_app,
        "foreign_app": foreign_app,
    }


@pytest.mark.parametrize("layout", (APPLICATION_TREE_LAYOUT, PYTHON_DISTRIBUTION_LAYOUT))
def test_issue_and_verify_application_tree_and_wheel_layouts(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
) -> None:
    repo: Path = accepted_repo["repo"]
    rev: str = accepted_repo["accept_rev"]
    staged = _stage_tree(repo, tmp_path / f"staged-{layout}", layout=layout)

    monkeypatch.setattr(runtime_module, "__file__", str(repo / "stochastic_warfare/simulation/runtime.py"))
    issued = issue_packaged_evidence_attestation(
        repo,
        staged,
        expected_commit=rev,
        artifact_layout=layout,
    )
    assert issued.revision == rev
    assert issued.accepted_claim_ids == (CLAIM_ID,)
    assert not (staged / ".git").exists()
    assert not (staged / "docs").exists()

    # Switch active runtime location to the staged no-Git package and verify via production loader.
    monkeypatch.setattr(runtime_module, "__file__", str(staged / "stochastic_warfare/simulation/runtime.py"))
    data_owner = staged if layout == APPLICATION_TREE_LAYOUT else staged / "stochastic_warfare/resources"
    loader = HistoricalClaimLedgerLoader(data_owner)
    loaded = (
        loader.load_packaged_scenario_catalog(data_owner / LEDGER_RELATIVE)
        if layout == PYTHON_DISTRIBUTION_LAYOUT
        else loader.load_scenario_catalog(data_owner / LEDGER_RELATIVE)
    )
    summary = loaded.scenario_summary(SCENARIO_RELATIVE)
    verified = verify_packaged_distribution(staged, expected_commit=rev)
    checkout_summary = accepted_repo["checkout_summary"]
    assert summary.aggregate_disposition is ClaimDisposition.PRODUCTION_VALIDATED
    assert summary.aggregate_disposition == checkout_summary.aggregate_disposition
    assert summary.accepted_claim_ids == checkout_summary.accepted_claim_ids == (CLAIM_ID,)
    assert summary.current_engine_regression_evidence == checkout_summary.current_engine_regression_evidence
    assert summary.claims == checkout_summary.claims
    if layout == APPLICATION_TREE_LAYOUT:
        assert summary == checkout_summary
        assert summary.ledger_sha256 == verified.ledger_sha256
    else:
        assert summary.ledger_sha256 == verified.projected_ledger_sha256
    assert verified.revision == rev
    assert verified.artifact_layout == layout
    assert verified.accepted_claim_ids == (CLAIM_ID,)


@pytest.mark.test_evidence("behavioral_oracle")
def test_issue_and_verify_via_cli_subprocesses_without_git(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
) -> None:
    repo: Path = accepted_repo["repo"]
    rev: str = accepted_repo["accept_rev"]
    staged = _stage_tree(repo, tmp_path / "cli-staged", layout=APPLICATION_TREE_LAYOUT)

    issued = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts/issue_packaged_evidence_attestation.py"),
            "--repository-root",
            str(repo),
            "--staged-root",
            str(staged),
            "--expected-commit",
            rev,
            "--artifact-layout",
            APPLICATION_TREE_LAYOUT,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert issued.returncode == 0, issued.stderr
    issued_payload = json.loads(issued.stdout)
    assert issued_payload["self_verified"] is True
    assert issued_payload["accepted_claim_ids"] == [CLAIM_ID]

    # Run verify_no_git_receipt.py via stdin (just like Docker/CI smoke) with PYTHONPATH=staged only.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(staged)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    verifier_source = (ROOT / "scripts/verify_no_git_receipt.py").read_text(encoding="utf-8")
    verified = subprocess.run(
        [
            sys.executable,
            "-B",
            "-",
            "--package-root",
            str(staged),
            "--verify-attestation",
            "--expected-commit",
            rev,
        ],
        input=verifier_source,
        cwd=staged,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr
    verified_payload = json.loads(verified.stdout)
    assert verified_payload["release_accepted"] is True
    assert verified_payload["revision"] == rev
    assert verified_payload["accepted_claim_ids"] == [CLAIM_ID]


@pytest.mark.test_evidence("behavioral_oracle")
def test_sdist_to_wheel_rebuild_without_git_and_tamper_rejection(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo: Path = accepted_repo["repo"]
    rev: str = accepted_repo["accept_rev"]

    # Stage an sdist-shaped directory without .git and issue sdist attestation.
    sdist_root = tmp_path / "sdist-root"
    copy_public_catalog(repo / "data", sdist_root / "data")
    shutil.copytree(
        repo / PACKAGED_EVIDENCE_RELATIVE_DIR,
        sdist_root / PACKAGED_EVIDENCE_RELATIVE_DIR,
        copy_function=shutil.copy2,
    )
    monkeypatch.setattr(runtime_module, "__file__", str(repo / "stochastic_warfare/simulation/runtime.py"))
    issue_packaged_evidence_attestation(
        repo,
        sdist_root,
        expected_commit=rev,
        artifact_layout="sdist",
        write_identity=False,
    )
    assert (sdist_root / SDIST_ATTESTATION_FILENAME).is_file()

    # Build a wheel tree from the sdist WITHOUT .git using pure-stdlib emit_wheel_attestation_from_sdist.
    wheel_root = _stage_tree(repo, tmp_path / "wheel-from-sdist", layout=PYTHON_DISTRIBUTION_LAYOUT)
    catalog_digest = catalog_manifest_digest(
        catalog_resource_manifest(wheel_root / "stochastic_warfare/resources/data"),
    )
    without_receipt = application_source_manifest_sha256(
        wheel_root,
        artifact_layout=PYTHON_DISTRIBUTION_LAYOUT,
        exclude_relative_paths=frozenset({ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()}),
    )
    emit_wheel_attestation_from_sdist(
        sdist_root,
        wheel_root,
        rev,
        catalog_sha256=catalog_digest.sha256,
        catalog_file_count=catalog_digest.file_count,
        source_manifest_without_receipt_sha256=without_receipt,
    )
    write_build_identity(wheel_root, rev, artifact_layout=PYTHON_DISTRIBUTION_LAYOUT)

    monkeypatch.setattr(runtime_module, "__file__", str(wheel_root / "stochastic_warfare/simulation/runtime.py"))
    verified = verify_packaged_distribution(wheel_root, expected_commit=rev)
    assert verified.revision == rev
    assert verified.accepted_claim_ids == (CLAIM_ID,)

    # Tampering with sdist attestation must fail closed before emitting a wheel receipt.
    tampered_sdist = tmp_path / "tampered-sdist"
    shutil.copytree(sdist_root, tampered_sdist, copy_function=shutil.copy2)
    sdist_receipt = tampered_sdist / SDIST_ATTESTATION_FILENAME
    raw = json.loads(sdist_receipt.read_text(encoding="utf-8"))
    raw["catalog_file_count"] = raw["catalog_file_count"] + 1
    sdist_receipt.write_text(json.dumps(raw, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="sdist packaged evidence attestation"):
        emit_wheel_attestation_from_sdist(
            tampered_sdist,
            tmp_path / "unused-wheel",
            rev,
            catalog_sha256=catalog_digest.sha256,
            catalog_file_count=catalog_digest.file_count,
            source_manifest_without_receipt_sha256=without_receipt,
        )


def test_issuer_rejects_dirty_repo_wrong_commit_docs_git_and_overlap(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo: Path = accepted_repo["repo"]
    rev: str = accepted_repo["accept_rev"]
    monkeypatch.setattr(runtime_module, "__file__", str(repo / "stochastic_warfare/simulation/runtime.py"))

    # Wrong commit
    staged_wrong = _stage_tree(repo, tmp_path / "wrong-commit", layout=APPLICATION_TREE_LAYOUT)
    with pytest.raises(ValueError, match="does not match expected build revision"):
        issue_packaged_evidence_attestation(repo, staged_wrong, expected_commit="a" * 39 + "b")

    # docs/ present in staged tree
    staged_docs = _stage_tree(repo, tmp_path / "has-docs", layout=APPLICATION_TREE_LAYOUT)
    (staged_docs / "docs").mkdir()
    with pytest.raises(ValueError, match="must not include docs/"):
        issue_packaged_evidence_attestation(repo, staged_docs, expected_commit=rev)

    # .git present in staged tree
    staged_git = _stage_tree(repo, tmp_path / "has-git", layout=APPLICATION_TREE_LAYOUT)
    (staged_git / ".git").mkdir()
    with pytest.raises(ValueError, match="must not contain .git metadata"):
        issue_packaged_evidence_attestation(repo, staged_git, expected_commit=rev)

    # Non-disjoint staged_root inside repo
    inside_repo = repo / "tmp_overlap_stage"
    inside_repo.mkdir()
    try:
        with pytest.raises(ValueError, match="must be disjoint"):
            issue_packaged_evidence_attestation(repo, inside_repo, expected_commit=rev)
    finally:
        shutil.rmtree(inside_repo)

    # Dirty repository
    dirty_repo = tmp_path / "dirty-repo"
    shutil.copytree(repo, dirty_repo, copy_function=shutil.copy2)
    (dirty_repo / "UNTRACKED.txt").write_text("dirty\n", encoding="utf-8")
    staged_dirty = _stage_tree(repo, tmp_path / "staged-for-dirty", layout=APPLICATION_TREE_LAYOUT)
    with pytest.raises(ValueError, match="dirty repository"):
        issue_packaged_evidence_attestation(dirty_repo, staged_dirty, expected_commit=rev)


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize(
    "tamper_case",
    (
        "source_revision_mismatch",
        "source_manifest_python_tamper",
        "foreign_receipt_only",
        "foreign_receipt_and_identity_pair",
        "stale_receipt_after_catalog_edit",
        "synthetic_fixture_receipt_rejected",
        "missing_receipt",
        "ledger_raw_bytes_tamper",
        "claim_content_tamper",
        "study_plan_tamper",
        "packaged_artifact_tamper",
        "packaged_artifact_missing",
        "extra_packaged_evidence_file",
        "nested_packaged_evidence_dir",
        "symlinked_packaged_artifact",
        "hardlinked_packaged_artifact",
        "symlinked_receipt",
        "hardlinked_receipt",
        "receipt_duplicate_json_key",
        "receipt_git_proof_false",
        "receipt_self_digest_mismatch",
        "production_input_drift_with_forged_receipt",
    ),
)
def test_tamper_matrix_fails_closed(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper_case: str,
) -> None:
    rev: str = accepted_repo["accept_rev"]
    staged = tmp_path / f"tamper-{tamper_case}"
    shutil.copytree(accepted_repo["attested_app"], staged, copy_function=shutil.copy2)

    receipt_path = staged / ATTESTATION_RECEIPT_RELATIVE_PATH
    artifact_path = staged / ARTIFACT_RELATIVE
    ledger_path = staged / LEDGER_RELATIVE
    plan_path = staged / PLAN_RELATIVE
    scenario_path = staged / SCENARIO_RELATIVE

    if tamper_case == "source_revision_mismatch":
        other_commit = ("1" if rev[0] != "1" else "2") + rev[1:]
        _reseal_identity(staged, other_commit)
    elif tamper_case == "source_manifest_python_tamper":
        init_py = staged / "stochastic_warfare/__init__.py"
        init_py.write_text(init_py.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    elif tamper_case in ("foreign_receipt_only", "foreign_receipt_and_identity_pair"):
        foreign_staged: Path = accepted_repo["foreign_app"]
        shutil.copy2(foreign_staged / ATTESTATION_RECEIPT_RELATIVE_PATH, receipt_path)
        if tamper_case == "foreign_receipt_and_identity_pair":
            shutil.copy2(foreign_staged / "stochastic_warfare/_build_identity.json", staged / "stochastic_warfare/_build_identity.json")
            # Also confirm foreign pair copied onto a modified code tree fails closed.
            init_py = staged / "stochastic_warfare/__init__.py"
            init_py.write_text(init_py.read_text(encoding="utf-8") + "\n# different image\n", encoding="utf-8")
    elif tamper_case == "stale_receipt_after_catalog_edit":
        other_scenario = staged / "data/scenarios/test_campaign/scenario.yaml"
        other_scenario.write_text(other_scenario.read_text(encoding="utf-8") + "\n# stale edit\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "synthetic_fixture_receipt_rejected":
        receipt_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "purpose": "synthetic-fixture-only",
                    "revision": rev,
                    "artifact_layout": APPLICATION_TREE_LAYOUT,
                    "catalog_sha256": "0" * 64,
                    "catalog_file_count": 1,
                    "ledger_bytes_sha256": "0" * 64,
                    "ledger_sha256": "0" * 64,
                    "projected_ledger_sha256": "0" * 64,
                    "claims": [],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
        _reseal_identity(staged, rev)
        monkeypatch.setattr(runtime_module, "__file__", str(staged / "stochastic_warfare/simulation/runtime.py"))
        with pytest.raises(ValueError, match="accepted artifact.*unavailable or invalid"):
            HistoricalClaimLedgerLoader(staged).load(ledger_path)
        return
    elif tamper_case == "missing_receipt":
        receipt_path.unlink()
        _reseal_identity(staged, rev)
    elif tamper_case == "ledger_raw_bytes_tamper":
        ledger_path.write_text(ledger_path.read_text(encoding="utf-8") + "\n# comment\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "claim_content_tamper":
        payload = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        payload["documented_outcomes"][0]["notes"] = "Tampered claim text."
        scenario_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "study_plan_tamper":
        payload = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
        payload["sources"][0]["citation"] = "Tampered citation."
        plan_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "packaged_artifact_tamper":
        artifact_path.write_bytes(artifact_path.read_bytes() + b" ")
        _reseal_identity(staged, rev)
    elif tamper_case == "packaged_artifact_missing":
        artifact_path.unlink()
        _reseal_identity(staged, rev)
    elif tamper_case == "extra_packaged_evidence_file":
        (staged / PACKAGED_EVIDENCE_RELATIVE_DIR / "unexpected.json").write_text("{}\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "nested_packaged_evidence_dir":
        nested = staged / PACKAGED_EVIDENCE_RELATIVE_DIR / "subdir"
        nested.mkdir()
        (nested / "nested.json").write_text("{}\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "symlinked_packaged_artifact":
        external = tmp_path / "external-artifact.json"
        shutil.copy2(artifact_path, external)
        artifact_path.unlink()
        artifact_path.symlink_to(external)
    elif tamper_case == "hardlinked_packaged_artifact":
        os.link(artifact_path, tmp_path / "hardlinked-artifact.json")
    elif tamper_case == "symlinked_receipt":
        external = tmp_path / "external-receipt.json"
        shutil.copy2(receipt_path, external)
        receipt_path.unlink()
        receipt_path.symlink_to(external)
    elif tamper_case == "hardlinked_receipt":
        os.link(receipt_path, tmp_path / "hardlinked-receipt.json")
    elif tamper_case == "receipt_duplicate_json_key":
        text = receipt_path.read_text(encoding="utf-8").strip()
        receipt_path.write_text(text[:-1] + ',"schema_version":2}\n', encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "receipt_git_proof_false":
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        payload["claims"][0]["artifact"]["git_proof"]["code_and_dependencies_unchanged_since_execution"] = False
        payload.pop("receipt_sha256")
        payload["receipt_sha256"] = canonical_sha256(payload)
        receipt_path.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "receipt_self_digest_mismatch":
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        digest = payload["receipt_sha256"]
        payload["receipt_sha256"] = ("0" if digest[0] != "0" else "1") + digest[1:]
        receipt_path.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    elif tamper_case == "production_input_drift_with_forged_receipt":
        # Modify an active unit YAML and forge catalog_sha256 + receipt_sha256 + BuildIdentity.
        # Live SimulationRuntimeFactory().prepare() must still catch the data_revision / loadout drift!
        unit_yaml = staged / "data/eras/ancient_medieval/units/english_longbowman.yaml"
        unit_yaml.write_text(unit_yaml.read_text(encoding="utf-8") + "\n# mutated unit\n", encoding="utf-8")
        new_catalog = catalog_manifest_digest(catalog_resource_manifest(staged / "data"))
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
        payload["catalog_sha256"] = new_catalog.sha256
        payload["catalog_file_count"] = new_catalog.file_count
        payload["source_manifest_without_receipt_sha256"] = application_source_manifest_sha256(
            staged,
            artifact_layout=APPLICATION_TREE_LAYOUT,
            exclude_relative_paths=frozenset({ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()}),
        )
        payload.pop("receipt_sha256")
        payload["receipt_sha256"] = canonical_sha256(payload)
        receipt_path.write_text(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        _reseal_identity(staged, rev)
    else:
        raise AssertionError(f"unhandled tamper case {tamper_case!r}")

    monkeypatch.setattr(runtime_module, "__file__", str(staged / "stochastic_warfare/simulation/runtime.py"))
    with pytest.raises(ValueError):
        HistoricalClaimLedgerLoader(staged).load(ledger_path)


def test_git_first_never_falls_back_from_broken_git_to_packaged_attestation(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    staged = tmp_path / "broken-git-package"
    shutil.copytree(accepted_repo["attested_app"], staged, copy_function=shutil.copy2)

    # Plant a corrupt .git marker inside the otherwise valid attested package.
    (staged / ".git").write_text("gitdir: /nonexistent/broken/gitdir\n", encoding="utf-8")
    monkeypatch.setattr(runtime_module, "__file__", str(staged / "stochastic_warfare/simulation/runtime.py"))
    with pytest.raises(ValueError):
        HistoricalClaimLedgerLoader(staged).load(staged / LEDGER_RELATIVE)


@pytest.mark.test_evidence("behavioral_oracle")
def test_zero_accepted_package_rejects_unexpected_packaged_evidence(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo: Path = accepted_repo["repo"]
    rev: str = accepted_repo["accept_rev"]
    staged = _stage_tree(repo, tmp_path / "zero-accepted", layout=APPLICATION_TREE_LAYOUT)

    # Reset ledger to zero accepted claims and remove packaged evidence.
    scenario_payload = yaml.safe_load((staged / SCENARIO_RELATIVE).read_text(encoding="utf-8"))
    content_sha256 = _claim_content_sha256(scenario_payload["documented_outcomes"])
    _write_yaml(staged / LEDGER_RELATIVE, _ledger_payload(staged, content_sha256=content_sha256, accepted_evidence=None))
    shutil.rmtree(staged / PACKAGED_EVIDENCE_RELATIVE_DIR)
    write_build_identity(staged, rev, artifact_layout=APPLICATION_TREE_LAYOUT)

    monkeypatch.setattr(runtime_module, "__file__", str(staged / "stochastic_warfare/simulation/runtime.py"))
    loaded = HistoricalClaimLedgerLoader(staged).load(staged / LEDGER_RELATIVE)
    assert loaded.scenario_summary(SCENARIO_RELATIVE).aggregate_disposition is ClaimDisposition.UNSUPPORTED
    verified = verify_packaged_distribution(staged, expected_commit=rev)
    assert verified.revision == rev
    assert verified.accepted_claim_ids == ()

    # Drop an unexpected evidence JSON into the zero-accepted package -> must fail closed.
    unexpected_dir = staged / PACKAGED_EVIDENCE_RELATIVE_DIR
    unexpected_dir.mkdir(parents=True)
    (unexpected_dir / "stray.json").write_text("{}\n", encoding="utf-8")
    _reseal_identity(staged, rev)
    with pytest.raises(ValueError, match="unexpected files for a zero-accepted ledger"):
        HistoricalClaimLedgerLoader(staged).load(staged / LEDGER_RELATIVE)


def test_parse_attestation_receipt_rejects_non_integer_and_trailing_tokens() -> None:
    with pytest.raises(ValueError, match="non-integer"):
        parse_attestation_receipt(b'{"schema_version": 2.0}')
    with pytest.raises(ValueError, match="strict UTF-8 JSON"):
        parse_attestation_receipt(b'{"schema_version": 2} trailing')
