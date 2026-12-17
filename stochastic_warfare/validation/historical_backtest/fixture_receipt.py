"""Check the contents of a separately pinned synthetic fixture, not historical evidence.

The caller verifies the external test anchor and captures the package/catalog
subjects. This module neither authenticates those subjects nor grants a ledger
permission to publish an accepted claim.
"""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import re
from typing import Any

import yaml

from stochastic_warfare.build_identity import APPLICATION_TREE_LAYOUT, PYTHON_DISTRIBUTION_LAYOUT
from stochastic_warfare.core.strict_yaml import load_yaml_unique

from ._verified_claims import ArtifactFacts, ClaimFacts, claim_facts
from .claims import (
    ClaimSurface,
    HistoricalClaimLedger,
    HistoricalClaimLedgerLoader,
    _sha256,
)
from .common import canonical_sha256, require_relative_posix_path, require_stable_id, require_trimmed
from .staged_catalog import _directory


_RECEIPT_KEYS = frozenset(
    {
        "schema_version",
        "purpose",
        "revision",
        "artifact_layout",
        "catalog_sha256",
        "catalog_file_count",
        "ledger_bytes_sha256",
        "ledger_sha256",
        "projected_ledger_sha256",
        "claims",
    }
)
# Version 1 mirrors the compact facts. Adding an internal dataclass field must
# not silently admit a new, unchecked wire field.
_CLAIM_KEYS = frozenset({"claim_id", "scenario_path", "content_sha256", "metric_ids", "artifact"})
_ARTIFACT_KEYS = frozenset(
    {
        "study_id",
        "artifact_path",
        "artifact_sha256",
        "plan_sha256",
        "execution_commit",
        "execution_ledger_path",
        "execution_ledger_sha256",
        "predeclaration_revision",
        "predeclaration_plan_path",
        "predeclaration_contract_sha256",
        "intended_use",
        "event_scope",
    }
)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key in fixture receipt")
    return result


def _not_an_integer(value: str) -> None:
    raise ValueError(f"unexpected non-integer JSON number {value!r} in fixture receipt")


def _exact_object(raw: Any, keys: frozenset[str], name: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.keys() != keys:
        raise ValueError(f"invalid fields in fixture {name}")
    return raw


def _commit(value: Any, name: str) -> str:
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError(f"{name} must be a lowercase 40-hex revision")
    return value


def _text(value: Any, name: str) -> str:
    text = require_trimmed(value, field_name=name)
    if not text.isprintable():
        raise ValueError(f"{name} must be printable text")
    return text


def _path(value: Any, name: str) -> str:
    text = require_relative_posix_path(_text(value, name), field_name=name)
    if PureWindowsPath(text).drive:
        raise ValueError(f"{name} must not be a drive path")
    return text


def _claim_row(value: Any) -> ClaimFacts:
    row = _exact_object(value, _CLAIM_KEYS, "claim")
    artifact = ArtifactFacts(**_exact_object(row["artifact"], _ARTIFACT_KEYS, "artifact"))
    require_stable_id(artifact.study_id, field_name="study_id")
    _path(artifact.artifact_path, "artifact_path")
    for name in ("artifact_sha256", "plan_sha256", "execution_ledger_sha256", "predeclaration_contract_sha256"):
        _sha256(getattr(artifact, name), field_name=name)
    _commit(artifact.execution_commit, "execution_commit")
    if artifact.execution_ledger_path != "data/validation/historical_claims.yaml":
        raise ValueError("noncanonical fixture execution_ledger_path")
    if len(set(_commit(artifact.predeclaration_revision, "predeclaration_revision"))) == 1:
        raise ValueError("sentinel fixture predeclaration_revision")
    _path(artifact.predeclaration_plan_path, "predeclaration_plan_path")
    _text(artifact.intended_use, "intended_use")
    _text(artifact.event_scope, "event_scope")

    if not isinstance(row["metric_ids"], list):
        raise ValueError("fixture metric_ids must be an ordered array")
    return ClaimFacts(
        claim_id=require_stable_id(row["claim_id"], field_name="claim_id"),
        scenario_path=_path(row["scenario_path"], "scenario_path"),
        content_sha256=_sha256(row["content_sha256"], field_name="content_sha256"),
        metric_ids=tuple(_text(metric, "metric_id") for metric in row["metric_ids"]),
        artifact=artifact,
    )


def _join_claims(rows: list[Any], ledger: HistoricalClaimLedger) -> tuple[str, ...]:
    ids: list[str] = []
    by_path: dict[str, str] = {}
    by_digest: dict[str, ClaimFacts] = {}
    accepted_claims = (claim for claim in ledger.claims if claim.accepted_evidence is not None)
    for claim, value in zip(accepted_claims, rows, strict=True):
        accepted = claim.accepted_evidence
        if accepted is None or claim.surface is not ClaimSurface.SCENARIO_DOCUMENTED_OUTCOMES:
            raise ValueError("ineligible fixture claim surface")
        row = _claim_row(value)
        artifact = row.artifact
        if (
            artifact.study_id != accepted.study_id
            or artifact.artifact_path != accepted.artifact_path
            or artifact.artifact_sha256 != accepted.artifact_sha256
            or row != claim_facts(claim, accepted, artifact)
        ):
            raise ValueError(f"fixture receipt does not match accepted reference for {claim.claim_id!r}")

        # A path cannot name different bytes. Copies at distinct paths can
        # describe the same artifact, but not different metadata or scenarios.
        digest = artifact.artifact_sha256
        previous = by_digest.setdefault(digest, row)
        if (
            by_path.setdefault(artifact.artifact_path, digest) != digest
            or previous.scenario_path != row.scenario_path
            or replace(previous.artifact, artifact_path=artifact.artifact_path) != artifact
        ):
            raise ValueError("conflicting shared fixture artifact facts")
        ids.append(claim.claim_id)
    return tuple(ids)


def verify_receipt_claims(
    receipt_bytes: bytes,
    *,
    layout: str,
    commit: str,
    catalog_sha256: str,
    catalog_file_count: int,
    ledger_bytes: bytes,
    catalog_root: Path,
    catalog_scenarios: tuple[str, ...],
) -> tuple[str, ...]:
    """Return only the ordered fixture IDs after structural and local source checks.

    Plan, execution, predeclaration, intended use and event scope are assertions
    of the pinned fixture. No underlying study, Git history or verdict is verified.
    """
    if type(receipt_bytes) is not bytes or type(ledger_bytes) is not bytes:
        raise ValueError("fixture receipt and ledger must be captured bytes")
    receipt = _exact_object(
        json.loads(
            receipt_bytes.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=_not_an_integer,
            parse_constant=_not_an_integer,
        ),
        _RECEIPT_KEYS,
        "receipt",
    )
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1:
        raise ValueError("fixture receipt schema_version must be the strict integer 1")
    if receipt["purpose"] != "synthetic-fixture-only":
        raise ValueError("invalid fixture receipt purpose")
    if type(layout) is not str or layout not in (APPLICATION_TREE_LAYOUT, PYTHON_DISTRIBUTION_LAYOUT):
        raise ValueError("invalid fixture artifact layout")
    if receipt["artifact_layout"] != layout or receipt["revision"] != _commit(commit, "commit"):
        raise ValueError("fixture receipt does not match package identity")
    if type(catalog_sha256) is not str or receipt["catalog_sha256"] != _sha256(
        catalog_sha256, field_name="catalog_sha256"
    ):
        raise ValueError("fixture catalog digest mismatch")
    if (
        type(catalog_file_count) is not int
        or catalog_file_count <= 0
        or type(receipt["catalog_file_count"]) is not int
        or receipt["catalog_file_count"] != catalog_file_count
    ):
        raise ValueError("invalid or mismatched fixture catalog file count")
    if receipt["ledger_bytes_sha256"] != sha256(ledger_bytes).hexdigest():
        raise ValueError("fixture ledger bytes digest mismatch")
    if not isinstance(receipt["claims"], list):
        raise ValueError("fixture claims must be an ordered array")

    try:
        raw = load_yaml_unique(ledger_bytes.decode("utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError("invalid fixture ledger YAML") from exc
    ledger = HistoricalClaimLedger.model_validate(raw, strict=True)
    digest = canonical_sha256({k: v for k, v in raw.items() if k != "ledger_sha256"})
    if ledger.ledger_sha256 != digest or receipt["ledger_sha256"] != digest:
        raise ValueError("full fixture ledger digest mismatch")
    ids = _join_claims(receipt["claims"], ledger)

    if not isinstance(catalog_root, Path) or catalog_root.name != "data":
        raise ValueError("fixture catalog must be the layout-owned data directory")
    loader = HistoricalClaimLedgerLoader(_directory(catalog_root).parent)
    try:
        projection = loader._audit_fixture_projection(raw, catalog_scenarios=catalog_scenarios)
    except yaml.YAMLError as exc:
        raise ValueError("invalid YAML in fixture scenario source") from exc
    if receipt["projected_ledger_sha256"] != projection.ledger_sha256:
        raise ValueError("projected fixture ledger digest mismatch")
    return ids
