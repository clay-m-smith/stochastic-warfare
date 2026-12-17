"""Full-audit controls; descriptive metadata stubs are not promotion evidence."""

from dataclasses import FrozenInstanceError, asdict
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from stochastic_warfare.validation.historical_backtest.claims import (
    ClaimSourceKind,
    HistoricalClaimLedgerLoader,
    scan_historical_claim_sources,
)
from stochastic_warfare.validation.historical_backtest.common import canonical_sha256
from tests.unit.validation.test_historical_integrity import (
    _review_candidate,
    _unsupported_claim,
    _write_claim_ledger,
    _write_synthetic_scenario_claim,
)


@pytest.fixture
def unsupported_ledger(tmp_path: Path) -> Path:
    """Both rows are unsupported; only the scenario row belongs in a package."""
    scenario = _write_synthetic_scenario_claim(tmp_path)
    document_path = "docs/guide/synthetic.md"
    text = "Synthetic historical validation disclosure."
    document = tmp_path / document_path
    document.parent.mkdir(parents=True)
    document.write_text(text + "\n", encoding="utf-8")
    claim = _unsupported_claim(
        claim_id="docs.synthetic.disclosure",
        repository_path=document_path,
        scenario_path=None,
        surface="documentation_claim",
        locator={"kind": "required_text", "text": text, "expected_occurrences": 1},
        normalized_content={"kind": "required_text", "text": text, "occurrences": 1},
    )
    (candidate,) = scan_historical_claim_sources(tmp_path, source_kinds=frozenset({ClaimSourceKind.PUBLIC_DOCUMENT}))
    return _write_claim_ledger(
        tmp_path,
        [claim, scenario],
        claim_source_reviews=[_review_candidate(candidate, claim_ids=[claim["claim_id"]])],
    )


@pytest.mark.test_evidence("behavioral_oracle")
def test_inspection_distinguishes_file_bytes_from_both_canonical_digests(
    tmp_path: Path, unsupported_ledger: Path
) -> None:
    loader = HistoricalClaimLedgerLoader(tmp_path)
    original = unsupported_ledger.read_bytes()
    payload = yaml.safe_load(original)
    del payload["ledger_sha256"]
    full_digest = canonical_sha256(payload)
    projected_digest = canonical_sha256(
        {
            **payload,
            "ledger_id": "historical_claim_dispositions.packaged.v2",
            "claims": [payload["claims"][1]],  # scenario only; the first row describes the document
            "claim_source_reviews": [r for r in payload["claim_source_reviews"] if r["source_kind"] == "scenario_yaml"],
        }
    )
    assert full_digest == loader.load(unsupported_ledger).ledger_sha256
    assert projected_digest == loader.load_packaged_scenario_catalog(unsupported_ledger).ledger_sha256
    assert projected_digest != full_digest

    first = loader.inspect_checked_inputs(unsupported_ledger)
    # A blank line is inert YAML; text I/O would normalize its CRLF before hashing.
    unsupported_ledger.write_bytes(b"\r\n" + original)
    second = loader.inspect_checked_inputs(unsupported_ledger)

    assert first.ledger_bytes_sha256 == sha256(original).hexdigest()
    assert second.ledger_bytes_sha256 == sha256(unsupported_ledger.read_bytes()).hexdigest()
    assert second.ledger_bytes_sha256 != first.ledger_bytes_sha256
    assert first.ledger_sha256 == second.ledger_sha256 == full_digest
    assert first.projected_ledger_sha256 == second.projected_ledger_sha256 == projected_digest
    assert first.claims == second.claims == ()
    with pytest.raises(FrozenInstanceError):
        first.claims = ()
    with pytest.raises((TypeError, ValueError)):
        loader.inspect_checked_inputs(first)


def test_inspection_rejects_stale_repository_source_even_when_projection_passes(
    tmp_path: Path, unsupported_ledger: Path
) -> None:
    loader = HistoricalClaimLedgerLoader(tmp_path)
    # Prime the same loader before changing a source, without changing ledger bytes.
    assert loader.inspect_checked_inputs(unsupported_ledger).claims == ()
    (tmp_path / "docs/guide/synthetic.md").unlink()
    projected = loader.load_packaged_scenario_catalog(unsupported_ledger)
    assert tuple(row.claim_id for row in projected.claims) == ("scenario.inventoried.documented-outcomes",)
    with pytest.raises(ValueError, match=r"digest_mismatches=.*docs\.synthetic\.disclosure"):
        loader.inspect_checked_inputs(unsupported_ledger)


@pytest.mark.test_evidence("behavioral_oracle")
def test_inspection_rejects_bad_full_digest_after_change_to_discarded_row(
    tmp_path: Path, unsupported_ledger: Path
) -> None:
    payload = yaml.safe_load(unsupported_ledger.read_bytes())
    payload["claims"][0]["limitation"] = "Changed repository-only disclosure."
    unsupported_ledger.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="ledger digest does not match"):
        HistoricalClaimLedgerLoader(tmp_path).inspect_checked_inputs(unsupported_ledger)


def test_descriptive_helpers_copy_only_compact_metadata() -> None:
    # No artifact, study, verdict or ledger is constructed or verified here.
    from stochastic_warfare.validation.historical_backtest._verified_claims import artifact_facts, claim_facts

    path = "docs/evidence/synthetic.json"
    receipt = SimpleNamespace(
        revision="12" * 20, plan_repository_path="plans/synthetic.yaml", contract_sha256="34" * 32
    )
    artifact = SimpleNamespace(
        study_id="synthetic",
        artifact_sha256="56" * 32,
        plan_sha256="78" * 32,
        execution_ledger_path="data/validation/historical_claims.yaml",
        execution_ledger_sha256="9a" * 32,
        execution=SimpleNamespace(code_revision=SimpleNamespace(commit="bc" * 20), predeclaration_receipt=receipt),
        plan=SimpleNamespace(
            intended_use="Metadata test only.",
            gating_metrics=(SimpleNamespace(source_event_boundary="Test boundary."),),
        ),
    )
    descriptor = artifact_facts(path, artifact)
    assert asdict(descriptor) == {
        "study_id": artifact.study_id,
        "artifact_path": path,
        "artifact_sha256": artifact.artifact_sha256,
        "plan_sha256": artifact.plan_sha256,
        "execution_commit": artifact.execution.code_revision.commit,
        "execution_ledger_path": artifact.execution_ledger_path,
        "execution_ledger_sha256": artifact.execution_ledger_sha256,
        "predeclaration_revision": receipt.revision,
        "predeclaration_plan_path": receipt.plan_repository_path,
        "predeclaration_contract_sha256": receipt.contract_sha256,
        "intended_use": artifact.plan.intended_use,
        "event_scope": artifact.plan.gating_metrics[0].source_event_boundary,
    }
    with pytest.raises(FrozenInstanceError):
        descriptor.study_id = "changed"

    ids = ("metric-b", "metric-a")
    claim = SimpleNamespace(
        claim_id="synthetic.row",
        scenario_path="data/scenarios/synthetic/scenario.yaml",
        content_sha256="de" * 32,
        metric_scope=ids,
    )
    reference = SimpleNamespace(metric_bindings=tuple(SimpleNamespace(claim_metric=i, study_metric_id=i) for i in ids))
    row = claim_facts(claim, reference, descriptor)
    assert asdict(row) == {
        "claim_id": claim.claim_id,
        "scenario_path": claim.scenario_path,
        "content_sha256": claim.content_sha256,
        "metric_ids": ids,
        "artifact": asdict(descriptor),
    }
    claim.claim_id = "synthetic.other"
    other = claim_facts(claim, reference, descriptor)
    assert row.claim_id == "synthetic.row" and other.claim_id == "synthetic.other"
    assert row.artifact is other.artifact is descriptor
    with pytest.raises(FrozenInstanceError):
        row.metric_ids = ()
