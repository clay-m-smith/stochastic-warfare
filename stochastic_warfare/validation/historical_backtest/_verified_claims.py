"""Compact in-process descriptions of repository-checked inputs, not proof of acceptance."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .artifacts import CompletedHistoricalArtifact
    from .claims import AcceptedHistoricalEvidence, HistoricalClaim


@dataclass(frozen=True, slots=True)
class ArtifactFacts:
    """Metadata shared by claims bound to the same checked artifact."""

    study_id: str
    artifact_path: str
    artifact_sha256: str
    plan_sha256: str
    execution_commit: str
    execution_ledger_path: str
    execution_ledger_sha256: str
    predeclaration_revision: str
    predeclaration_plan_path: str
    predeclaration_contract_sha256: str
    intended_use: str
    event_scope: str


@dataclass(frozen=True, slots=True)
class ClaimFacts:
    """One checked claim and its study metric IDs in claim-declared order."""

    claim_id: str
    scenario_path: str
    content_sha256: str
    metric_ids: tuple[str, ...]
    artifact: ArtifactFacts


@dataclass(frozen=True, slots=True)
class CheckedLedgerInputs:
    """Ledger digests and accepted references from one repository audit."""

    ledger_bytes_sha256: str
    ledger_sha256: str
    projected_ledger_sha256: str
    claims: tuple[ClaimFacts, ...]


def artifact_facts(artifact_path: str, artifact: CompletedHistoricalArtifact) -> ArtifactFacts:
    """Copy artifact metadata after repository verification."""
    receipt = artifact.execution.predeclaration_receipt
    if receipt is None:
        raise ValueError(f"checked artifact {artifact_path!r} lacks a predeclaration receipt")
    return ArtifactFacts(
        study_id=artifact.study_id,
        artifact_path=artifact_path,
        artifact_sha256=artifact.artifact_sha256,
        plan_sha256=artifact.plan_sha256,
        execution_commit=artifact.execution.code_revision.commit,
        execution_ledger_path=artifact.execution_ledger_path,
        execution_ledger_sha256=artifact.execution_ledger_sha256,
        predeclaration_revision=receipt.revision,
        predeclaration_plan_path=receipt.plan_repository_path,
        predeclaration_contract_sha256=receipt.contract_sha256,
        intended_use=artifact.plan.intended_use,
        event_scope=artifact.plan.gating_metrics[0].source_event_boundary,
    )


def claim_facts(claim: HistoricalClaim, accepted: AcceptedHistoricalEvidence, artifact: ArtifactFacts) -> ClaimFacts:
    """Copy a checked claim's bindings and retain its shared artifact metadata."""
    if claim.scenario_path is None:
        raise ValueError(f"checked claim {claim.claim_id!r} lacks a scenario path")
    return ClaimFacts(
        claim_id=claim.claim_id,
        scenario_path=claim.scenario_path,
        content_sha256=claim.content_sha256,
        metric_ids=tuple(binding.study_metric_id for binding in accepted.metric_bindings),
        artifact=artifact,
    )
