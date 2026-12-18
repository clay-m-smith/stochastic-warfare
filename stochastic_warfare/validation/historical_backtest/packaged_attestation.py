"""Build-time issuance and fail-closed no-Git verification of packaged evidence.

Repository checkouts remain Git-first: a checkout containing ``.git`` must pass
full Git ancestry, committed-ledger, predeclaration, and code-drift checks and
never falls back to a packaged attestation.

For immutable no-``.git``, no-``docs/`` distributions (Docker application trees
and installed Python wheels), this module issues one strict canonical build-time
receipt (``stochastic_warfare/_claim_provenance.json``) after running the
complete repository/Git verification, stages the minimal accepted artifacts at
one canonical non-documentation boundary (``data/validation/packaged_evidence``),
and verifies that receipt alongside live catalog, plan, artifact, and
``SimulationRuntimeFactory`` preparation checks at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
from typing import TYPE_CHECKING, Any, Mapping

from stochastic_warfare.application_paths import (
    CatalogResourceFile,
    catalog_manifest_digest,
)
from stochastic_warfare.build_identity import (
    APPLICATION_TREE_LAYOUT,
    BUILD_IDENTITY_RELATIVE_PATH,
    BuildIdentity,
    BuildIdentityError,
    PYTHON_DISTRIBUTION_LAYOUT,
    _iter_source_files,
    _read_regular_file,
    _reject_duplicate_json_keys,
    _reject_json_constant,
    _source_manifest_leaf,
    _validate_identity_payload,
    application_source_manifest_sha256,
    captured_source_manifest_sha256,
    find_application_root,
    load_verified_build_identity,
    write_build_identity,
)
from stochastic_warfare.catalog_ownership import (
    is_private_catalog_directory,
    require_public_catalog_path,
)
from stochastic_warfare.core.strict_yaml import load_yaml_unique

from ._verified_claims import ArtifactFacts, ClaimFacts, artifact_facts, claim_facts
from .common import (
    canonical_json_bytes,
    canonical_sha256,
    require_no_symlink_path,
    require_relative_posix_path,
    require_stable_id,
    require_trimmed,
    resolve_repository_path,
)
from .staged_catalog import _LEDGER, _capture, _directory

if TYPE_CHECKING:
    from .artifacts import CompletedHistoricalArtifact
    from .claims import HistoricalClaimLedger


ATTESTATION_SCHEMA_VERSION = 2
ATTESTATION_PURPOSE = "packaged-accepted-evidence-attestation"
SDIST_ATTESTATION_PURPOSE = "sdist-accepted-evidence-attestation"
ATTESTATION_RECEIPT_RELATIVE_PATH = Path("stochastic_warfare/_claim_provenance.json")
SDIST_ATTESTATION_FILENAME = "PACKAGED_EVIDENCE_ATTESTATION.json"
PACKAGED_EVIDENCE_RELATIVE_DIR = PurePosixPath("data/validation/packaged_evidence")
CANONICAL_LEDGER_RELATIVE_PATH = "data/validation/historical_claims.yaml"

_COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")

_DATA_OWNER_RELATIVE = {
    APPLICATION_TREE_LAYOUT: Path("."),
    PYTHON_DISTRIBUTION_LAYOUT: Path("stochastic_warfare/resources"),
}

_RECEIPT_KEYS = frozenset(
    {
        "schema_version",
        "purpose",
        "revision",
        "artifact_layout",
        "source_manifest_without_receipt_sha256",
        "catalog_sha256",
        "catalog_file_count",
        "evidence_root",
        "evidence_files",
        "evidence_manifest_sha256",
        "ledger_path",
        "ledger_bytes_sha256",
        "ledger_sha256",
        "projected_ledger_sha256",
        "repository_audit",
        "claims",
        "receipt_sha256",
    }
)
_SDIST_RECEIPT_KEYS = _RECEIPT_KEYS - {
    "artifact_layout",
    "source_manifest_without_receipt_sha256",
}
_REPOSITORY_AUDIT_KEYS = frozenset(
    {
        "build_commit",
        "clean_worktree",
        "full_claim_audit_passed",
        "production_validated_claims",
    }
)
_EVIDENCE_FILE_KEYS = frozenset({"path", "size", "sha256"})
_CLAIM_KEYS = frozenset(
    {
        "claim_id",
        "repository_path",
        "scenario_path",
        "content_sha256",
        "metric_bindings",
        "artifact",
    }
)
_METRIC_BINDING_KEYS = frozenset({"claim_metric", "study_metric_id"})
_ARTIFACT_KEYS = frozenset(
    {
        "study_id",
        "artifact_path",
        "packaged_artifact_path",
        "artifact_file_bytes_sha256",
        "artifact_sha256",
        "plan_path",
        "plan_bytes_sha256",
        "plan_sha256",
        "sources_sha256",
        "source_ids",
        "execution_commit",
        "execution_ledger_path",
        "execution_ledger_sha256",
        "predeclaration_revision",
        "predeclaration_plan_path",
        "predeclaration_contract_sha256",
        "intended_use",
        "event_scope",
        "git_proof",
        "production_inputs",
    }
)
_GIT_PROOF_KEYS = frozenset(
    {
        "build_commit",
        "execution_commit_is_ancestor_of_build",
        "predeclaration_is_ancestor_of_execution",
        "predeclaration_plan_matches_contract",
        "execution_ledger_verified_at_commit",
        "code_and_dependencies_unchanged_since_execution",
    }
)
_PRODUCTION_INPUT_KEYS = frozenset(
    {
        "scenario_path",
        "data_root",
        "variant_id",
        "source_fingerprint",
        "config_fingerprint",
        "authored_roster",
        "data_revision",
        "data_file_count",
        "effective_era_id",
        "era_config_sha256",
        "era_runtime_contract_sha256",
        "loaded_roster",
        "loaded_typed_roster",
        "catalog_revision",
        "doctrine_catalog_fingerprint",
        "loaded_roster_loadout_fingerprint",
        "initial_unit_assignments",
    }
)


@dataclass(frozen=True, slots=True)
class PackagedEvidenceFile:
    """One immutable accepted-artifact JSON file in the canonical boundary."""

    path: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class PackagedAttestationVerification:
    """Verified runtime summary from one fail-closed no-Git attestation check."""

    revision: str
    artifact_layout: str
    source_manifest_sha256: str
    source_manifest_without_receipt_sha256: str
    catalog_sha256: str
    catalog_file_count: int
    evidence_manifest_sha256: str
    evidence_file_count: int
    ledger_bytes_sha256: str
    ledger_sha256: str
    projected_ledger_sha256: str
    receipt_sha256: str
    accepted_claim_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class IssuedPackagedAttestation:
    """Result returned by the build-time attestation issuer."""

    revision: str
    artifact_layout: str
    receipt_path: Path
    receipt_sha256: str
    identity_path: Path | None
    catalog_sha256: str
    evidence_manifest_sha256: str
    accepted_claim_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _EvidenceCapture:
    files: tuple[PackagedEvidenceFile, ...]
    manifest_sha256: str
    stamps: dict[str, tuple[int, ...]]
    directory_stamp: tuple[int, ...] | None


@dataclass(frozen=True, slots=True)
class _CatalogCapture:
    manifest: tuple[CatalogResourceFile, ...]
    members: dict[Path, tuple[CatalogResourceFile, tuple[int, ...]]]


def _stamp(meta: os.stat_result) -> tuple[int, ...]:
    return (
        meta.st_dev,
        meta.st_ino,
        meta.st_mode,
        meta.st_size,
        meta.st_mtime_ns,
        meta.st_ctime_ns,
        meta.st_nlink,
    )


def _file_stamp(meta: os.stat_result, path: Path) -> tuple[int, ...]:
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        raise ValueError(f"packaged attestation requires an unaliased regular file: {path}")
    return _stamp(meta)


def _read_unaliased(path: Path) -> tuple[bytes, tuple[int, ...]]:
    try:
        payload, meta = _read_regular_file(
            path,
            display_path=str(path),
            require_single_link=True,
        )
    except BuildIdentityError as exc:
        raise ValueError(str(exc)) from exc
    return payload, _file_stamp(meta, path)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key in packaged evidence attestation")
    return result


def _reject_float_or_constant(value: str) -> None:
    raise ValueError(f"unexpected non-integer JSON token {value!r} in packaged evidence attestation")


def _exact_object(raw: Any, keys: frozenset[str], name: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.keys() != keys:
        raise ValueError(f"invalid fields in packaged attestation {name}")
    return raw


def _strict_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be a strict integer >= {minimum}")
    return value


def _strict_true(value: Any, name: str) -> bool:
    if type(value) is not bool or value is not True:
        raise ValueError(f"{name} must be the strict boolean true")
    return True


def _commit(value: Any, name: str) -> str:
    if type(value) is not str or _COMMIT_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase 40-hex commit")
    if len(set(value)) == 1:
        raise ValueError(f"{name} must not be a sentinel commit")
    return value


def _digest(value: Any, name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a lowercase 64-hex SHA-256 digest")
    if len(set(value)) == 1:
        raise ValueError(f"{name} must not be a sentinel digest")
    return value


def _printable_text(value: Any, name: str) -> str:
    text = require_trimmed(value, field_name=name)
    if not text.isprintable():
        raise ValueError(f"{name} must be printable text")
    return text


def _posix_path(value: Any, name: str) -> str:
    text = require_relative_posix_path(_printable_text(value, name), field_name=name)
    if PureWindowsPath(text).drive:
        raise ValueError(f"{name} must not be a drive path")
    return text


def _packaged_evidence_path(value: Any, name: str) -> str:
    text = _posix_path(value, name)
    path = PurePosixPath(text)
    if (
        len(path.parts) != 4
        or path.parent != PACKAGED_EVIDENCE_RELATIVE_DIR
        or not path.name.endswith(".json")
        or path.name.startswith(".")
    ):
        raise ValueError(
            f"{name} must be a direct JSON file below {PACKAGED_EVIDENCE_RELATIVE_DIR.as_posix()}",
        )
    return text


def _evidence_manifest_sha256(files: tuple[PackagedEvidenceFile, ...]) -> str:
    return canonical_sha256(
        [{"path": item.path, "size": item.size, "sha256": item.sha256} for item in files],
    )


def _git_command(repository_root: Path, *arguments: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", os.fspath(repository_root), *arguments],
        check=False,
        capture_output=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"Git verification failed ({' '.join(arguments)}): {detail or 'non-zero exit'}")
    return completed.stdout


def _has_git_marker_between(package_root: Path, data_owner_root: Path) -> bool:
    """Inspect package_root and path down to data_owner_root for any .git marker."""
    pkg = package_root.resolve()
    owner = data_owner_root.resolve()
    if not owner.is_relative_to(pkg):
        raise ValueError("data owner root escapes package root")
    current = owner
    while True:
        try:
            (current / ".git").lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ValueError(f"cannot inspect .git marker under {current}") from exc
        else:
            return True
        if current == pkg:
            break
        current = current.parent
    return False


def resolve_packaged_attestation_root(data_owner_root: Path) -> tuple[Path, BuildIdentity] | None:
    """Return ``(package_root, BuildIdentity)`` only for a genuine no-Git package.

    Git-first invariant: if any ``.git`` marker exists at or above ``data_owner_root``
    (bounded above by ``package_root`` only when a verified build identity seals a
    nested installed wheel), return ``None`` so callers stay on the Git path and
    never fall back from a broken or dirty Git worktree.
    """
    owner = data_owner_root.absolute()
    require_public_catalog_path(owner, directory=True)
    owner_resolved = owner.resolve()

    try:
        package_root = find_application_root(owner_resolved)
    except BuildIdentityError:
        return None

    if _has_git_marker_between(package_root, owner_resolved):
        return None

    identity = load_verified_build_identity(owner_resolved)
    expected_owner = (package_root / _DATA_OWNER_RELATIVE[identity.artifact_layout]).resolve()
    if owner_resolved != expected_owner:
        raise ValueError(
            "packaged ledger root does not match the build identity's canonical data owner",
        )
    return package_root, identity


def capture_packaged_evidence_manifest(
    data_owner_root: Path,
    *,
    require_single_link: bool = True,
    seen_inodes: set[tuple[int, int]] | None = None,
) -> _EvidenceCapture:
    """Capture the exact canonical packaged evidence directory without aliasing."""
    owner = _directory(data_owner_root)
    data_dir = _directory(owner / "data")
    validation_dir = _directory(data_dir / "validation")
    evidence_dir = validation_dir / PACKAGED_EVIDENCE_RELATIVE_DIR.name

    seen = set() if seen_inodes is None else seen_inodes
    try:
        before = evidence_dir.lstat()
    except FileNotFoundError:
        return _EvidenceCapture(
            files=(),
            manifest_sha256=_evidence_manifest_sha256(()),
            stamps={},
            directory_stamp=None,
        )
    except OSError as exc:
        raise ValueError(f"cannot inspect packaged evidence directory: {evidence_dir}") from exc

    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise ValueError("packaged evidence root must be a regular non-symlink directory")
    dir_id = (before.st_dev, before.st_ino)
    ancestor_ids = {
        (meta.st_dev, meta.st_ino)
        for meta in (owner.lstat(), data_dir.lstat(), validation_dir.lstat())
    }
    if dir_id in ancestor_ids:
        raise ValueError("packaged evidence directory aliases an ancestor directory")
    seen.add(dir_id)

    files: list[PackagedEvidenceFile] = []
    stamps: dict[str, tuple[int, ...]] = {}
    with os.scandir(evidence_dir) as entries:
        for entry in sorted(entries, key=lambda item: item.name):
            path = evidence_dir / entry.name
            meta = path.lstat()
            if stat.S_ISLNK(meta.st_mode):
                raise ValueError(f"packaged evidence does not permit symlinks: {entry.name!r}")
            if stat.S_ISDIR(meta.st_mode) or is_private_catalog_directory(entry.name):
                raise ValueError(
                    f"packaged evidence does not permit nested directories: {entry.name!r}",
                )
            if not stat.S_ISREG(meta.st_mode):
                raise ValueError(f"packaged evidence entry must be a regular file: {entry.name!r}")
            if not entry.name.endswith(".json") or entry.name.startswith("."):
                raise ValueError(
                    f"unexpected non-evidence file in packaged evidence directory: {entry.name!r}",
                )
            relative = (PACKAGED_EVIDENCE_RELATIVE_DIR / entry.name).as_posix()
            try:
                payload, opened_meta = _read_regular_file(
                    path,
                    display_path=relative,
                    require_single_link=require_single_link,
                )
            except BuildIdentityError as exc:
                raise ValueError(str(exc)) from exc
            file_id = (opened_meta.st_dev, opened_meta.st_ino)
            if file_id in seen:
                raise ValueError(f"packaged evidence file aliases another subject: {relative!r}")
            seen.add(file_id)
            stamps[relative] = (
                _file_stamp(opened_meta, path) if require_single_link else _stamp(opened_meta)
            )
            files.append(
                PackagedEvidenceFile(
                    path=relative,
                    size=len(payload),
                    sha256=sha256(payload).hexdigest(),
                ),
            )

    after = evidence_dir.lstat()
    if (
        not os.path.samestat(before, after)
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ctime_ns != after.st_ctime_ns
    ):
        raise ValueError("packaged evidence directory changed during capture")

    ordered = tuple(files)
    return _EvidenceCapture(
        files=ordered,
        manifest_sha256=_evidence_manifest_sha256(ordered),
        stamps=stamps,
        directory_stamp=_stamp(before),
    )


def ensure_empty_packaged_evidence_boundary(data_owner_root: Path) -> None:
    """Fail closed if a zero-accepted package contains unexpected evidence files."""
    capture = capture_packaged_evidence_manifest(data_owner_root, require_single_link=True)
    if capture.files:
        raise ValueError(
            "packaged evidence directory contains unexpected files for a zero-accepted ledger: "
            + repr(tuple(item.path for item in capture.files)),
        )


def _validate_production_inputs(raw: Any) -> dict[str, Any]:
    obj = _exact_object(raw, _PRODUCTION_INPUT_KEYS, "production_inputs")
    _posix_path(obj["scenario_path"], "production_inputs.scenario_path")
    _posix_path(obj["data_root"], "production_inputs.data_root")
    _printable_text(obj["variant_id"], "production_inputs.variant_id")
    for field_name in (
        "source_fingerprint",
        "config_fingerprint",
        "data_revision",
        "era_config_sha256",
        "era_runtime_contract_sha256",
        "catalog_revision",
        "doctrine_catalog_fingerprint",
        "loaded_roster_loadout_fingerprint",
    ):
        _digest(obj[field_name], f"production_inputs.{field_name}")
    _strict_int(obj["data_file_count"], "production_inputs.data_file_count", minimum=1)
    _printable_text(obj["effective_era_id"], "production_inputs.effective_era_id")

    for roster_field in ("authored_roster", "loaded_roster"):
        roster = obj[roster_field]
        if not isinstance(roster, list) or not roster:
            raise ValueError(f"production_inputs.{roster_field} must be a nonempty list")
        for row in roster:
            if not isinstance(row, list) or len(row) != 2:
                raise ValueError(f"production_inputs.{roster_field} entries must have 2 elements")
            _printable_text(row[0], f"{roster_field}.side")
            _strict_int(row[1], f"{roster_field}.count", minimum=1)

    typed_roster = obj["loaded_typed_roster"]
    if not isinstance(typed_roster, list) or not typed_roster:
        raise ValueError("production_inputs.loaded_typed_roster must be a nonempty list")
    for row in typed_roster:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError("production_inputs.loaded_typed_roster entries must have 3 elements")
        _printable_text(row[0], "loaded_typed_roster.unit_id")
        _printable_text(row[1], "loaded_typed_roster.unit_type")
        _printable_text(row[2], "loaded_typed_roster.side")

    assignments = obj["initial_unit_assignments"]
    if not isinstance(assignments, list) or not assignments:
        raise ValueError("production_inputs.initial_unit_assignments must be a nonempty list")
    for row in assignments:
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError("production_inputs.initial_unit_assignments entries must have 4 elements")
        _printable_text(row[0], "initial_unit_assignments.unit_id")
        _printable_text(row[1], "initial_unit_assignments.side")
        if row[2] is not None:
            _printable_text(row[2], "initial_unit_assignments.commander_profile_id")
        if row[3] is not None:
            _printable_text(row[3], "initial_unit_assignments.doctrine_school_id")
    return obj


def parse_attestation_receipt(
    receipt_bytes: bytes,
    *,
    sdist: bool = False,
) -> dict[str, Any]:
    """Strictly parse and self-validate one canonical attestation receipt."""
    if type(receipt_bytes) is not bytes:
        raise ValueError("packaged attestation receipt must be raw bytes")
    try:
        raw = json.loads(
            receipt_bytes.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_float=_reject_float_or_constant,
            parse_constant=_reject_float_or_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("packaged attestation receipt must be strict UTF-8 JSON") from exc

    expected_keys = _SDIST_RECEIPT_KEYS if sdist else _RECEIPT_KEYS
    receipt = _exact_object(raw, expected_keys, "receipt")
    if _strict_int(receipt["schema_version"], "schema_version", minimum=1) != ATTESTATION_SCHEMA_VERSION:
        raise ValueError(f"packaged attestation schema_version must be {ATTESTATION_SCHEMA_VERSION}")
    expected_purpose = SDIST_ATTESTATION_PURPOSE if sdist else ATTESTATION_PURPOSE
    if receipt["purpose"] != expected_purpose:
        raise ValueError(f"invalid packaged attestation purpose {receipt['purpose']!r}")

    persisted_digest = _digest(receipt["receipt_sha256"], "receipt_sha256")
    payload_without_digest = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    if canonical_sha256(payload_without_digest) != persisted_digest:
        raise ValueError("packaged attestation receipt_sha256 self-digest mismatch")

    revision = _commit(receipt["revision"], "revision")
    if not sdist:
        layout = receipt["artifact_layout"]
        if type(layout) is not str or layout not in (APPLICATION_TREE_LAYOUT, PYTHON_DISTRIBUTION_LAYOUT):
            raise ValueError("invalid packaged attestation artifact_layout")
        _digest(receipt["source_manifest_without_receipt_sha256"], "source_manifest_without_receipt_sha256")

    _digest(receipt["catalog_sha256"], "catalog_sha256")
    _strict_int(receipt["catalog_file_count"], "catalog_file_count", minimum=1)
    if receipt["evidence_root"] != PACKAGED_EVIDENCE_RELATIVE_DIR.as_posix():
        raise ValueError("noncanonical packaged attestation evidence_root")
    if receipt["ledger_path"] != CANONICAL_LEDGER_RELATIVE_PATH:
        raise ValueError("noncanonical packaged attestation ledger_path")
    _digest(receipt["ledger_bytes_sha256"], "ledger_bytes_sha256")
    _digest(receipt["ledger_sha256"], "ledger_sha256")
    _digest(receipt["projected_ledger_sha256"], "projected_ledger_sha256")

    raw_evidence = receipt["evidence_files"]
    if not isinstance(raw_evidence, list):
        raise ValueError("packaged attestation evidence_files must be an ordered list")
    evidence_items: list[PackagedEvidenceFile] = []
    for entry in raw_evidence:
        item = _exact_object(entry, _EVIDENCE_FILE_KEYS, "evidence_file")
        evidence_items.append(
            PackagedEvidenceFile(
                path=_packaged_evidence_path(item["path"], "evidence_file.path"),
                size=_strict_int(item["size"], "evidence_file.size", minimum=1),
                sha256=_digest(item["sha256"], "evidence_file.sha256"),
            ),
        )
    evidence_paths = [item.path for item in evidence_items]
    if evidence_paths != sorted(set(evidence_paths)):
        raise ValueError("packaged attestation evidence_files must be sorted and unique")
    if _evidence_manifest_sha256(tuple(evidence_items)) != _digest(
        receipt["evidence_manifest_sha256"],
        "evidence_manifest_sha256",
    ):
        raise ValueError("packaged attestation evidence_manifest_sha256 mismatch")

    repo_audit = _exact_object(receipt["repository_audit"], _REPOSITORY_AUDIT_KEYS, "repository_audit")
    if _commit(repo_audit["build_commit"], "repository_audit.build_commit") != revision:
        raise ValueError("repository_audit.build_commit differs from receipt revision")
    _strict_true(repo_audit["clean_worktree"], "repository_audit.clean_worktree")
    _strict_true(repo_audit["full_claim_audit_passed"], "repository_audit.full_claim_audit_passed")

    raw_claims = receipt["claims"]
    if not isinstance(raw_claims, list):
        raise ValueError("packaged attestation claims must be an ordered list")
    if (
        _strict_int(repo_audit["production_validated_claims"], "repository_audit.production_validated_claims")
        != len(raw_claims)
    ):
        raise ValueError("repository_audit.production_validated_claims differs from claims length")

    evidence_by_path = {item.path: item for item in evidence_items}
    referenced_evidence_paths: set[str] = set()
    seen_claim_ids: list[str] = []
    by_artifact_digest: dict[str, dict[str, Any]] = {}
    for entry in raw_claims:
        claim_row = _exact_object(entry, _CLAIM_KEYS, "claim")
        claim_id = require_stable_id(claim_row["claim_id"], field_name="claim.claim_id")
        seen_claim_ids.append(claim_id)
        repo_path = _posix_path(claim_row["repository_path"], "claim.repository_path")
        scenario_path = _posix_path(claim_row["scenario_path"], "claim.scenario_path")
        if repo_path != scenario_path:
            raise ValueError("packaged attestation claim repository_path must equal scenario_path")
        _digest(claim_row["content_sha256"], "claim.content_sha256")
        bindings = claim_row["metric_bindings"]
        if not isinstance(bindings, list) or not bindings:
            raise ValueError("packaged attestation claim metric_bindings must be a nonempty list")
        seen_metrics: set[str] = set()
        for binding_raw in bindings:
            binding = _exact_object(binding_raw, _METRIC_BINDING_KEYS, "metric_binding")
            cm = _printable_text(binding["claim_metric"], "metric_binding.claim_metric")
            sm = _printable_text(binding["study_metric_id"], "metric_binding.study_metric_id")
            if cm != sm or cm in seen_metrics:
                raise ValueError("packaged attestation metric_bindings must be exact and unique")
            seen_metrics.add(cm)

        art = _exact_object(claim_row["artifact"], _ARTIFACT_KEYS, "artifact")
        require_stable_id(art["study_id"], field_name="artifact.study_id")
        _posix_path(art["artifact_path"], "artifact.artifact_path")
        pkg_path = _packaged_evidence_path(art["packaged_artifact_path"], "artifact.packaged_artifact_path")
        file_sha = _digest(art["artifact_file_bytes_sha256"], "artifact.artifact_file_bytes_sha256")
        if pkg_path not in evidence_by_path or evidence_by_path[pkg_path].sha256 != file_sha:
            raise ValueError("packaged attestation artifact does not match evidence_files manifest")
        referenced_evidence_paths.add(pkg_path)
        art_sha = _digest(art["artifact_sha256"], "artifact.artifact_sha256")
        _posix_path(art["plan_path"], "artifact.plan_path")
        _digest(art["plan_bytes_sha256"], "artifact.plan_bytes_sha256")
        _digest(art["plan_sha256"], "artifact.plan_sha256")
        _digest(art["sources_sha256"], "artifact.sources_sha256")
        source_ids = art["source_ids"]
        if not isinstance(source_ids, list) or not source_ids:
            raise ValueError("artifact.source_ids must be a nonempty list")
        normalized_sources = [_printable_text(item, "artifact.source_ids entry") for item in source_ids]
        if len(normalized_sources) != len(set(normalized_sources)):
            raise ValueError("artifact.source_ids must be unique")
        _commit(art["execution_commit"], "artifact.execution_commit")
        if art["execution_ledger_path"] != CANONICAL_LEDGER_RELATIVE_PATH:
            raise ValueError("noncanonical artifact.execution_ledger_path")
        _digest(art["execution_ledger_sha256"], "artifact.execution_ledger_sha256")
        _commit(art["predeclaration_revision"], "artifact.predeclaration_revision")
        if _posix_path(art["predeclaration_plan_path"], "artifact.predeclaration_plan_path") != art["plan_path"]:
            raise ValueError("artifact.predeclaration_plan_path must match artifact.plan_path")
        _digest(art["predeclaration_contract_sha256"], "artifact.predeclaration_contract_sha256")
        _printable_text(art["intended_use"], "artifact.intended_use")
        _printable_text(art["event_scope"], "artifact.event_scope")

        git_proof = _exact_object(art["git_proof"], _GIT_PROOF_KEYS, "git_proof")
        if _commit(git_proof["build_commit"], "git_proof.build_commit") != revision:
            raise ValueError("git_proof.build_commit differs from receipt revision")
        for flag in (
            "execution_commit_is_ancestor_of_build",
            "predeclaration_is_ancestor_of_execution",
            "predeclaration_plan_matches_contract",
            "execution_ledger_verified_at_commit",
            "code_and_dependencies_unchanged_since_execution",
        ):
            _strict_true(git_proof[flag], f"git_proof.{flag}")

        prod = _validate_production_inputs(art["production_inputs"])
        if prod["scenario_path"] != scenario_path:
            raise ValueError("artifact.production_inputs.scenario_path differs from claim scenario_path")

        previous = by_artifact_digest.setdefault(art_sha, art)
        if previous != art:
            raise ValueError("conflicting metadata for shared packaged artifact")

    if seen_claim_ids != sorted(set(seen_claim_ids)):
        raise ValueError("packaged attestation claims must be sorted and unique by claim_id")
    if referenced_evidence_paths != set(evidence_by_path):
        raise ValueError("packaged attestation evidence_files contains unreferenced entries")
    return receipt


def _capture_live_production_inputs(
    data_owner_root: Path,
    *,
    scenario_path: str,
    data_root: str,
    variant_id: str,
    calibration_patch: Mapping[str, Any],
    seed: int,
    maximum_ticks: int,
    expected_commit: str | None = None,
) -> dict[str, Any]:
    from stochastic_warfare.simulation.runtime import (
        AnalysisVariant,
        SimulationRuntimeFactory,
    )

    prepared = SimulationRuntimeFactory().prepare(
        data_owner_root / scenario_path,
        data_owner_root / data_root,
        (
            AnalysisVariant(
                variant_id=variant_id,
                calibration_patch=dict(calibration_patch),
            ),
        ),
    )
    if prepared.code_revision.dirty:
        raise ValueError("production preparation observed a dirty code revision")
    if expected_commit is not None and prepared.code_revision.commit != expected_commit:
        raise ValueError(
            "production preparation code revision differs from verified package commit",
        )
    variant = prepared.variant(variant_id)
    session = prepared.build(
        variant,
        seed=seed,
        max_ticks=maximum_ticks,
    )
    units_by_id = {
        unit.entity_id: unit
        for side_units in session.context.units_by_side.values()
        for unit in side_units
    }
    loaded_typed_roster = [
        [assignment.unit_id, units_by_id[assignment.unit_id].unit_type, assignment.side]
        for assignment in session.initial_unit_assignments
    ]
    initial_unit_assignments = [
        [
            assignment.unit_id,
            assignment.side,
            assignment.commander_profile_id,
            assignment.doctrine_school_id,
        ]
        for assignment in session.initial_unit_assignments
    ]
    return {
        "scenario_path": scenario_path,
        "data_root": data_root,
        "variant_id": variant_id,
        "source_fingerprint": prepared.source_fingerprint,
        "config_fingerprint": variant.config_fingerprint,
        "authored_roster": [[side, count] for side, count in prepared.authored_roster],
        "data_revision": prepared.data_revision,
        "data_file_count": prepared.data_file_count,
        "effective_era_id": variant.era_runtime_contract.selected_registry_id,
        "era_config_sha256": canonical_sha256(variant.era_config.model_dump(mode="json")),
        "era_runtime_contract_sha256": canonical_sha256(
            variant.era_runtime_contract.model_dump(mode="json"),
        ),
        "loaded_roster": [[side, count] for side, count in session.loaded_roster],
        "loaded_typed_roster": loaded_typed_roster,
        "catalog_revision": session.catalog_revision,
        "doctrine_catalog_fingerprint": session.doctrine_catalog_fingerprint,
        "loaded_roster_loadout_fingerprint": session.loaded_roster_loadout_fingerprint,
        "initial_unit_assignments": initial_unit_assignments,
    }


def _artifact_production_inputs(artifact: CompletedHistoricalArtifact) -> dict[str, Any]:
    execution = artifact.execution
    return {
        "scenario_path": execution.scenario_path,
        "data_root": execution.data_root,
        "variant_id": execution.variant_id,
        "source_fingerprint": execution.source_fingerprint,
        "config_fingerprint": execution.config_fingerprint,
        "authored_roster": [[side, count] for side, count in execution.authored_roster],
        "data_revision": execution.data_revision,
        "data_file_count": execution.data_file_count,
        "effective_era_id": execution.effective_era_id,
        "era_config_sha256": execution.era_config_sha256,
        "era_runtime_contract_sha256": execution.era_runtime_contract_sha256,
        "loaded_roster": [[side, count] for side, count in execution.loaded_roster],
        "loaded_typed_roster": [
            [unit.unit_id, unit.unit_type, unit.side] for unit in execution.loaded_typed_roster
        ],
        "catalog_revision": execution.catalog_revision,
        "doctrine_catalog_fingerprint": execution.doctrine_catalog_fingerprint,
        "loaded_roster_loadout_fingerprint": execution.loaded_roster_loadout_fingerprint,
        "initial_unit_assignments": [
            [
                assignment.unit_id,
                assignment.side,
                assignment.commander_profile_id,
                assignment.doctrine_school_id,
            ]
            for assignment in execution.initial_unit_assignments
        ],
    }


def _root_chain_state(package_root: Path, data_owner_root: Path) -> tuple[tuple[int, ...], ...]:
    pkg = _directory(package_root)
    owner = _directory(data_owner_root)
    if _has_git_marker_between(pkg, owner):
        raise ValueError("packaged attestation target must not contain a .git marker")
    chain: list[tuple[int, ...]] = []
    for path in (*reversed(pkg.parents), pkg):
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode):
            raise ValueError(f"invalid package root component: {path}")
        chain.append((meta.st_dev, meta.st_ino, stat.S_IFMT(meta.st_mode)))
    pkg_dir_meta = _directory(pkg / ATTESTATION_RECEIPT_RELATIVE_PATH.parent).lstat()
    chain.append((pkg_dir_meta.st_dev, pkg_dir_meta.st_ino, stat.S_IFMT(pkg_dir_meta.st_mode)))
    if owner != pkg:
        owner_meta = owner.lstat()
        chain.append((owner_meta.st_dev, owner_meta.st_ino, stat.S_IFMT(owner_meta.st_mode)))
    return tuple(chain)


def _source_state(package_root: Path, layout: str) -> dict[str, tuple[int, ...]]:
    try:
        files = {
            relative: _file_stamp(path.lstat(), path)
            for path, relative in _iter_source_files(package_root, artifact_layout=layout)
        }
    except BuildIdentityError as exc:
        raise ValueError(str(exc)) from exc
    if ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix() not in files:
        raise ValueError("packaged attestation receipt is not an owned source manifest member")
    if len({stamp[:2] for stamp in files.values()}) != len(files):
        raise ValueError("packaged source paths alias another member")
    return files


def _catalog_state(catalog_dir: Path, seen_inodes: set[tuple[int, int]]) -> _CatalogCapture:
    metadata: dict[str, os.stat_result] = {}
    manifest = _capture(
        catalog_dir,
        seen_inodes,
        captured_metadata=metadata,
        sealed=True,
        require_single_link=True,
    )
    members: dict[Path, tuple[CatalogResourceFile, tuple[int, ...]]] = {}
    for entry in manifest:
        path = catalog_dir / entry.relative_path
        stamp = _file_stamp(metadata[entry.relative_path], path)
        if _file_stamp(path.lstat(), path) != stamp:
            raise ValueError(f"catalog member changed after capture: {path}")
        members[path] = (entry, stamp)
    return _CatalogCapture(manifest=manifest, members=members)


def _verify_source_manifest_bindings(
    package_root: Path,
    identity: BuildIdentity,
    receipt_bytes: bytes,
    expected_without_receipt_sha256: str,
    catalog: _CatalogCapture,
    sources: dict[str, tuple[int, ...]],
) -> None:
    receipt_relative = ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()
    full_manifest: list[dict[str, Any]] = []
    without_receipt_manifest: list[dict[str, Any]] = []
    for path, relative in _iter_source_files(package_root, artifact_layout=identity.artifact_layout):
        member = catalog.members.get(path)
        if member is None:
            payload, meta = _read_regular_file(path, display_path=relative, require_single_link=True)
            stamp = _file_stamp(meta, path)
            size, digest = len(payload), sha256(payload).hexdigest()
        else:
            entry, measured = member
            meta = path.lstat()
            stamp = _file_stamp(meta, path)
            if stamp != measured:
                raise ValueError(f"catalog member changed before source capture: {path}")
            size, digest = entry.size, entry.sha256
        if stamp != sources.get(relative):
            raise ValueError(f"packaged source member changed during manifest capture: {path}")
        leaf = _source_manifest_leaf(relative, meta, size=size, sha256=digest)
        full_manifest.append(leaf)
        if relative != receipt_relative:
            without_receipt_manifest.append(leaf)

    if len(full_manifest) != len(sources):
        raise ValueError("packaged source manifest members changed during capture")
    if captured_source_manifest_sha256(tuple(full_manifest)) != identity.source_manifest_sha256:
        raise ValueError("packaged source manifest differs from verified BuildIdentity digest")
    if captured_source_manifest_sha256(tuple(without_receipt_manifest)) != expected_without_receipt_sha256:
        raise ValueError(
            "packaged attestation source_manifest_without_receipt_sha256 does not match live source",
        )
    receipt_leaf = next((item for item in full_manifest if item["path"] == receipt_relative), None)
    if receipt_leaf is None or (receipt_leaf["size"], receipt_leaf["sha256"]) != (
        len(receipt_bytes),
        sha256(receipt_bytes).hexdigest(),
    ):
        raise ValueError("packaged BuildIdentity source manifest does not bind attestation receipt bytes")


def _verify_clean_repository_commit(repository_root: Path, expected_commit: str) -> str:
    checked_commit = _commit(expected_commit, "expected_commit")
    repo = _directory(repository_root)
    toplevel = _git_command(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip()
    if Path(toplevel).resolve() != repo:
        raise ValueError("repository_root must be the exact Git worktree root")
    head = _git_command(repo, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if head != checked_commit:
        raise ValueError(
            f"repository HEAD {head!r} does not match expected build revision {checked_commit!r}",
        )
    status = _git_command(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status:
        raise ValueError("refusing to issue packaged evidence attestation from a dirty repository")
    return checked_commit


def _verify_staged_application_source_parity(
    repository_root: Path,
    staged_root: Path,
    *,
    artifact_layout: str,
) -> None:
    """Confirm staged Python and root application files match the clean repo byte-for-byte."""
    receipt_relative = ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()
    repo_files = {
        relative: path
        for path, relative in _iter_source_files(
            repository_root,
            artifact_layout=artifact_layout,
            exclude_relative_paths=frozenset({receipt_relative}),
        )
    }
    staged_files = {
        relative: path
        for path, relative in _iter_source_files(
            staged_root,
            artifact_layout=artifact_layout,
            exclude_relative_paths=frozenset({receipt_relative}),
        )
        if not (
            artifact_layout == PYTHON_DISTRIBUTION_LAYOUT
            and relative.startswith("stochastic_warfare/resources/data/")
        )
    }
    if set(staged_files) != set(repo_files):
        missing = sorted(set(repo_files) - set(staged_files))
        extra = sorted(set(staged_files) - set(repo_files))
        raise ValueError(
            f"staged application source differs from repository: missing={missing[:5]!r}, extra={extra[:5]!r}",
        )
    for relative in sorted(repo_files):
        repo_bytes, _ = _read_regular_file(repo_files[relative], display_path=relative)
        staged_bytes, _ = _read_regular_file(
            staged_files[relative],
            display_path=relative,
            require_single_link=True,
        )
        if staged_bytes != repo_bytes:
            raise ValueError(f"staged application source file differs from repository: {relative!r}")


def _write_canonical_json(path: Path, payload: Mapping[str, Any]) -> bytes:
    require_no_symlink_path(path, field_name="attestation output path")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical_json_bytes(payload) + b"\n"
    path.write_bytes(raw)
    return raw


def issue_packaged_evidence_attestation(
    repository_root: Path,
    staged_root: Path,
    *,
    expected_commit: str,
    artifact_layout: str = APPLICATION_TREE_LAYOUT,
    stage_evidence: bool = True,
    write_identity: bool = True,
) -> IssuedPackagedAttestation:
    """Run full Git verification and emit one canonical build-time attestation receipt."""
    from .artifacts import CompletedHistoricalArtifact, load_historical_artifact
    from .claims import HistoricalClaimLedgerLoader
    from .studies import HistoricalStudyLoader, predeclaration_contract_sha256

    if artifact_layout not in (APPLICATION_TREE_LAYOUT, PYTHON_DISTRIBUTION_LAYOUT, "sdist"):
        raise ValueError(f"unsupported attestation layout {artifact_layout!r}")
    repo = _directory(repository_root)
    staged = _directory(staged_root)
    if repo.is_relative_to(staged) or staged.is_relative_to(repo):
        raise ValueError("repository_root and staged_root must be disjoint")

    revision = _verify_clean_repository_commit(repo, expected_commit)
    ledger_path = repo / CANONICAL_LEDGER_RELATIVE_PATH
    loader = HistoricalClaimLedgerLoader(repo)
    ledger, audit = loader.load_with_audit(ledger_path)
    checked_inputs = loader.inspect_checked_inputs(ledger_path)

    repo_seen: set[tuple[int, int]] = set()
    repo_catalog = _capture(repo / "data", repo_seen, sealed=False)
    repo_catalog_digest = catalog_manifest_digest(repo_catalog)
    if not any(
        entry.relative_path == _LEDGER and entry.sha256 == checked_inputs.ledger_bytes_sha256
        for entry in repo_catalog
    ):
        raise ValueError("repository catalog manifest does not bind audited ledger bytes")

    sdist_mode = artifact_layout == "sdist"
    data_owner = staged if sdist_mode else _directory(staged / _DATA_OWNER_RELATIVE[artifact_layout])
    if not sdist_mode:
        if _has_git_marker_between(staged, data_owner):
            raise ValueError("staged package root must not contain .git metadata")
        if (staged / "docs").exists() or (staged / "docs").is_symlink():
            raise ValueError("staged package root must not include docs/")

    staged_seen: set[tuple[int, int]] = set()
    staged_catalog = _capture(
        data_owner / "data",
        staged_seen,
        check_other_yaml=True,
        sealed=True,
        require_single_link=True,
    )
    if staged_catalog != repo_catalog:
        raise ValueError("staged catalog YAML manifest differs from clean repository catalog")

    if not sdist_mode:
        _verify_staged_application_source_parity(repo, staged, artifact_layout=artifact_layout)

    study_loader = HistoricalStudyLoader(repo)
    staged_evidence_dir = data_owner / PACKAGED_EVIDENCE_RELATIVE_DIR
    desired_evidence: dict[str, bytes] = {}
    claim_rows: list[dict[str, Any]] = []
    cached_artifacts: dict[str, tuple[CompletedHistoricalArtifact, bytes]] = {}
    cached_production: dict[str, dict[str, Any]] = {}

    for claim in ledger.claims:
        accepted = claim.accepted_evidence
        if accepted is None:
            continue
        if claim.scenario_path is None or claim.repository_path != claim.scenario_path:
            raise ValueError(f"accepted claim {claim.claim_id!r} lacks canonical scenario_path")

        cached = cached_artifacts.get(accepted.artifact_path)
        if cached is None:
            art_path = resolve_repository_path(repo, accepted.artifact_path, field_name="accepted artifact path")
            art_bytes, _ = _read_regular_file(art_path, display_path=accepted.artifact_path)
            loaded = load_historical_artifact(art_path)
            if not isinstance(loaded, CompletedHistoricalArtifact):
                raise ValueError(f"accepted artifact {accepted.artifact_path!r} is not completed evidence")
            cached_artifacts[accepted.artifact_path] = (loaded, art_bytes)
        else:
            loaded, art_bytes = cached

        predecl = loaded.execution.predeclaration_receipt
        if predecl is None:
            raise ValueError(f"accepted artifact for {claim.claim_id!r} lacks predeclaration receipt")
        plan_path = resolve_repository_path(repo, predecl.plan_repository_path, field_name="study plan path")
        plan_bytes, _ = _read_regular_file(plan_path, display_path=predecl.plan_repository_path)
        loaded_plan = study_loader.load(plan_path)
        if loaded_plan.plan_sha256 != loaded.plan_sha256 or loaded_plan.predeclaration_receipt != predecl:
            raise ValueError(f"study plan proof drifted for {claim.claim_id!r}")
        if predeclaration_contract_sha256(loaded_plan) != predecl.contract_sha256:
            raise ValueError(f"study predeclaration contract drifted for {claim.claim_id!r}")

        if accepted.artifact_path.startswith(f"{PACKAGED_EVIDENCE_RELATIVE_DIR.as_posix()}/"):
            pkg_artifact_path = _packaged_evidence_path(accepted.artifact_path, "packaged_artifact_path")
        else:
            pkg_artifact_path = (PACKAGED_EVIDENCE_RELATIVE_DIR / f"{loaded.artifact_sha256}.json").as_posix()
        existing_bytes = desired_evidence.get(pkg_artifact_path)
        if existing_bytes is not None and existing_bytes != art_bytes:
            raise ValueError(f"conflicting packaged artifact bytes at {pkg_artifact_path!r}")
        desired_evidence[pkg_artifact_path] = art_bytes

        prod_inputs = cached_production.get(loaded.artifact_sha256)
        if prod_inputs is None:
            live_inputs = _capture_live_production_inputs(
                repo,
                scenario_path=loaded_plan.scenario_path,
                data_root=loaded_plan.data_root,
                variant_id=loaded_plan.analysis.variant_id,
                calibration_patch=loaded_plan.analysis.calibration_patch,
                seed=loaded_plan.held_out_seeds[0],
                maximum_ticks=loaded_plan.maximum_ticks,
                expected_commit=revision,
            )
            artifact_inputs = _artifact_production_inputs(loaded)
            if live_inputs != artifact_inputs:
                raise ValueError(f"production inputs drifted for {claim.claim_id!r}")
            cached_production[loaded.artifact_sha256] = live_inputs
            prod_inputs = live_inputs

        claim_rows.append(
            {
                "claim_id": claim.claim_id,
                "repository_path": claim.repository_path,
                "scenario_path": claim.scenario_path,
                "content_sha256": claim.content_sha256,
                "metric_bindings": [
                    {
                        "claim_metric": binding.claim_metric,
                        "study_metric_id": binding.study_metric_id,
                    }
                    for binding in accepted.metric_bindings
                ],
                "artifact": {
                    "study_id": loaded.study_id,
                    "artifact_path": accepted.artifact_path,
                    "packaged_artifact_path": pkg_artifact_path,
                    "artifact_file_bytes_sha256": sha256(art_bytes).hexdigest(),
                    "artifact_sha256": loaded.artifact_sha256,
                    "plan_path": predecl.plan_repository_path,
                    "plan_bytes_sha256": sha256(plan_bytes).hexdigest(),
                    "plan_sha256": loaded.plan_sha256,
                    "sources_sha256": canonical_sha256(loaded_plan.sources),
                    "source_ids": [source.source_id for source in loaded_plan.sources],
                    "execution_commit": loaded.execution.code_revision.commit,
                    "execution_ledger_path": loaded.execution_ledger_path,
                    "execution_ledger_sha256": loaded.execution_ledger_sha256,
                    "predeclaration_revision": predecl.revision,
                    "predeclaration_plan_path": predecl.plan_repository_path,
                    "predeclaration_contract_sha256": predecl.contract_sha256,
                    "intended_use": loaded.plan.intended_use,
                    "event_scope": loaded.plan.gating_metrics[0].source_event_boundary,
                    "git_proof": {
                        "build_commit": revision,
                        "execution_commit_is_ancestor_of_build": True,
                        "predeclaration_is_ancestor_of_execution": True,
                        "predeclaration_plan_matches_contract": True,
                        "execution_ledger_verified_at_commit": True,
                        "code_and_dependencies_unchanged_since_execution": True,
                    },
                    "production_inputs": prod_inputs,
                },
            },
        )

    if stage_evidence:
        if desired_evidence:
            if staged_evidence_dir.is_symlink():
                raise ValueError("staged packaged evidence directory must not be a symlink")
            if staged_evidence_dir.exists():
                shutil.rmtree(staged_evidence_dir)
            staged_evidence_dir.mkdir(parents=True, exist_ok=True)
            for relative in sorted(desired_evidence):
                target = data_owner / relative
                target.write_bytes(desired_evidence[relative])
        elif staged_evidence_dir.exists() or staged_evidence_dir.is_symlink():
            if staged_evidence_dir.is_symlink():
                raise ValueError("staged packaged evidence directory must not be a symlink")
            ensure_empty_packaged_evidence_boundary(data_owner)

    evidence_capture = capture_packaged_evidence_manifest(
        data_owner,
        require_single_link=True,
        seen_inodes=staged_seen,
    )
    expected_evidence_files = tuple(
        PackagedEvidenceFile(
            path=relative,
            size=len(desired_evidence[relative]),
            sha256=sha256(desired_evidence[relative]).hexdigest(),
        )
        for relative in sorted(desired_evidence)
    )
    if evidence_capture.files != expected_evidence_files:
        raise ValueError("staged packaged evidence files do not match verified artifacts")

    receipt_payload: dict[str, Any] = {
        "schema_version": ATTESTATION_SCHEMA_VERSION,
        "purpose": SDIST_ATTESTATION_PURPOSE if sdist_mode else ATTESTATION_PURPOSE,
        "revision": revision,
        "catalog_sha256": repo_catalog_digest.sha256,
        "catalog_file_count": repo_catalog_digest.file_count,
        "evidence_root": PACKAGED_EVIDENCE_RELATIVE_DIR.as_posix(),
        "evidence_files": [
            {"path": item.path, "size": item.size, "sha256": item.sha256}
            for item in evidence_capture.files
        ],
        "evidence_manifest_sha256": evidence_capture.manifest_sha256,
        "ledger_path": CANONICAL_LEDGER_RELATIVE_PATH,
        "ledger_bytes_sha256": checked_inputs.ledger_bytes_sha256,
        "ledger_sha256": checked_inputs.ledger_sha256,
        "projected_ledger_sha256": checked_inputs.projected_ledger_sha256,
        "repository_audit": {
            "build_commit": revision,
            "clean_worktree": True,
            "full_claim_audit_passed": True,
            "production_validated_claims": audit.production_validated_claims,
        },
        "claims": claim_rows,
    }
    if not sdist_mode:
        receipt_relative = ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()
        receipt_payload["artifact_layout"] = artifact_layout
        receipt_payload["source_manifest_without_receipt_sha256"] = application_source_manifest_sha256(
            staged,
            artifact_layout=artifact_layout,
            exclude_relative_paths=frozenset({receipt_relative}),
        )
    receipt_payload["receipt_sha256"] = canonical_sha256(receipt_payload)

    receipt_path = (
        staged / SDIST_ATTESTATION_FILENAME
        if sdist_mode
        else staged / ATTESTATION_RECEIPT_RELATIVE_PATH
    )
    written_bytes = _write_canonical_json(receipt_path, receipt_payload)
    parse_attestation_receipt(written_bytes, sdist=sdist_mode)

    identity_path: Path | None = None
    if not sdist_mode and write_identity:
        identity_path = write_build_identity(staged, revision, artifact_layout=artifact_layout)

    # Confirm clean repository did not mutate during issuance.
    _verify_clean_repository_commit(repo, revision)
    if _capture(repo / "data", set(), sealed=False) != repo_catalog:
        raise ValueError("repository catalog changed during packaged attestation issuance")

    return IssuedPackagedAttestation(
        revision=revision,
        artifact_layout=artifact_layout,
        receipt_path=receipt_path,
        receipt_sha256=receipt_payload["receipt_sha256"],
        identity_path=identity_path,
        catalog_sha256=repo_catalog_digest.sha256,
        evidence_manifest_sha256=evidence_capture.manifest_sha256,
        accepted_claim_ids=tuple(row["claim_id"] for row in claim_rows),
    )


def verify_packaged_evidence_attestation(
    package_root: Path,
    data_owner_root: Path,
    ledger: HistoricalClaimLedger,
    ledger_path: Path,
) -> tuple[dict[str, ClaimFacts], PackagedAttestationVerification]:
    """Fail-closed runtime verification of a packaged attestation and live inputs."""
    from stochastic_warfare.simulation.scenario import load_campaign_scenario_config

    from .artifacts import CompletedHistoricalArtifact, load_historical_artifact
    from .claims import ClaimSurface, HistoricalClaimLedger, HistoricalClaimLedgerLoader
    from .studies import (
        HistoricalStudyPlan,
        predeclaration_contract_sha256,
        validate_historical_runtime_scope,
    )

    pkg = _directory(package_root)
    owner = _directory(data_owner_root)
    root_state = _root_chain_state(pkg, owner)

    identity_path = pkg / BUILD_IDENTITY_RELATIVE_PATH
    receipt_path = pkg / ATTESTATION_RECEIPT_RELATIVE_PATH
    identity_bytes, identity_stamp = _read_unaliased(identity_path)
    try:
        identity = _validate_identity_payload(
            json.loads(
                identity_bytes.decode("utf-8"),
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_json_constant,
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, BuildIdentityError) as exc:
        raise ValueError(f"packaged build identity is invalid: {exc}") from exc

    expected_owner = (pkg / _DATA_OWNER_RELATIVE[identity.artifact_layout]).resolve()
    if owner != expected_owner:
        raise ValueError("packaged data owner root does not match build identity layout")

    receipt_bytes, receipt_stamp = _read_unaliased(receipt_path)
    receipt = parse_attestation_receipt(receipt_bytes, sdist=False)
    if receipt["revision"] != identity.commit or receipt["artifact_layout"] != identity.artifact_layout:
        raise ValueError("packaged attestation receipt does not match BuildIdentity revision/layout")

    sources = _source_state(pkg, identity.artifact_layout)
    if sources[ATTESTATION_RECEIPT_RELATIVE_PATH.as_posix()] != receipt_stamp:
        raise ValueError("packaged attestation receipt changed before source manifest verification")

    catalog_dir = _directory(owner / "data")
    seen_inodes: set[tuple[int, int]] = set()
    catalog_state = _catalog_state(catalog_dir, seen_inodes)
    catalog_digest = catalog_manifest_digest(catalog_state.manifest)
    if (
        catalog_digest.sha256 != receipt["catalog_sha256"]
        or catalog_digest.file_count != receipt["catalog_file_count"]
    ):
        raise ValueError("packaged catalog manifest differs from build-time attestation")

    canonical_ledger = catalog_dir / _LEDGER
    if ledger_path.resolve() != canonical_ledger.resolve():
        raise ValueError("packaged ledger path is not the canonical catalog ledger")
    ledger_bytes, ledger_stamp = _read_unaliased(canonical_ledger)
    ledger_bytes_sha = sha256(ledger_bytes).hexdigest()
    if (
        CatalogResourceFile(_LEDGER, len(ledger_bytes), ledger_bytes_sha) not in catalog_state.manifest
        or ledger_bytes_sha != receipt["ledger_bytes_sha256"]
    ):
        raise ValueError("packaged ledger bytes differ from build-time attestation")

    raw_full = load_yaml_unique(ledger_bytes.decode("utf-8"))
    if not isinstance(raw_full, Mapping):
        raise ValueError("packaged ledger root must be a mapping")
    full_ledger_model = HistoricalClaimLedger.model_validate(raw_full, strict=True)
    full_digest = canonical_sha256({k: v for k, v in raw_full.items() if k != "ledger_sha256"})
    if full_ledger_model.ledger_sha256 != full_digest or full_digest != receipt["ledger_sha256"]:
        raise ValueError("packaged full ledger digest differs from build-time attestation")
    projected_digest = HistoricalClaimLedgerLoader._package_projection(raw_full)["ledger_sha256"]
    if projected_digest != receipt["projected_ledger_sha256"]:
        raise ValueError("packaged projected ledger digest differs from build-time attestation")
    if ledger.ledger_sha256 not in (full_digest, projected_digest):
        raise ValueError("loaded ledger digest does not match verified packaged ledger")

    evidence_state = capture_packaged_evidence_manifest(
        owner,
        require_single_link=True,
        seen_inodes=seen_inodes,
    )
    expected_evidence_files = tuple(
        PackagedEvidenceFile(path=item["path"], size=item["size"], sha256=item["sha256"])
        for item in receipt["evidence_files"]
    )
    if (
        evidence_state.files != expected_evidence_files
        or evidence_state.manifest_sha256 != receipt["evidence_manifest_sha256"]
    ):
        raise ValueError("packaged evidence directory does not match build-time attestation")

    _verify_source_manifest_bindings(
        pkg,
        identity,
        receipt_bytes,
        receipt["source_manifest_without_receipt_sha256"],
        catalog_state,
        sources,
    )

    accepted_claims = tuple(claim for claim in ledger.claims if claim.accepted_evidence is not None)
    full_accepted_ids = tuple(
        claim.claim_id for claim in full_ledger_model.claims if claim.accepted_evidence is not None
    )
    if tuple(claim.claim_id for claim in accepted_claims) != full_accepted_ids:
        raise ValueError("packaged ledger accepted claims differ from full ledger accepted claims")

    receipt_claims = receipt["claims"]
    if len(accepted_claims) != len(receipt_claims):
        raise ValueError("packaged attestation claim count differs from accepted ledger claims")

    checked: dict[str, ClaimFacts] = {}
    loaded_artifacts: dict[str, CompletedHistoricalArtifact] = {}
    verified_artifact_facts: dict[str, ArtifactFacts] = {}

    for claim, row in zip(accepted_claims, receipt_claims, strict=True):
        accepted = claim.accepted_evidence
        if accepted is None or claim.surface is not ClaimSurface.SCENARIO_DOCUMENTED_OUTCOMES:
            raise ValueError(f"ineligible packaged accepted claim {claim.claim_id!r}")
        if (
            row["claim_id"] != claim.claim_id
            or row["repository_path"] != claim.repository_path
            or row["scenario_path"] != claim.scenario_path
            or row["content_sha256"] != claim.content_sha256
        ):
            raise ValueError(f"packaged attestation claim metadata mismatch for {claim.claim_id!r}")

        expected_bindings = [
            {"claim_metric": b.claim_metric, "study_metric_id": b.study_metric_id}
            for b in accepted.metric_bindings
        ]
        if row["metric_bindings"] != expected_bindings:
            raise ValueError(f"packaged attestation metric bindings mismatch for {claim.claim_id!r}")

        art_row = row["artifact"]
        if (
            art_row["study_id"] != accepted.study_id
            or art_row["artifact_path"] != accepted.artifact_path
            or art_row["artifact_sha256"] != accepted.artifact_sha256
        ):
            raise ValueError(f"packaged attestation artifact reference mismatch for {claim.claim_id!r}")

        pkg_artifact_path = art_row["packaged_artifact_path"]
        artifact_file = resolve_repository_path(
            owner,
            pkg_artifact_path,
            field_name="packaged accepted artifact path",
        )
        art_bytes, art_stamp = _read_unaliased(artifact_file)
        if (
            sha256(art_bytes).hexdigest() != art_row["artifact_file_bytes_sha256"]
            or evidence_state.stamps.get(pkg_artifact_path) != art_stamp
        ):
            raise ValueError(f"packaged accepted artifact bytes drifted for {claim.claim_id!r}")

        artifact = loaded_artifacts.get(pkg_artifact_path)
        if artifact is None:
            reloaded = load_historical_artifact(artifact_file)
            if not isinstance(reloaded, CompletedHistoricalArtifact):
                raise ValueError(f"packaged artifact for {claim.claim_id!r} is not completed evidence")
            artifact = reloaded
            loaded_artifacts[pkg_artifact_path] = artifact

        ledger._validate_accepted_reference(claim, accepted, artifact)
        ledger._validate_claim_metric_evidence(claim, accepted, artifact)

        predecl = artifact.execution.predeclaration_receipt
        if predecl is None:
            raise ValueError(f"packaged artifact for {claim.claim_id!r} lacks predeclaration receipt")
        if (
            artifact.plan_sha256 != art_row["plan_sha256"]
            or artifact.execution.code_revision.commit != art_row["execution_commit"]
            or artifact.execution_ledger_path != art_row["execution_ledger_path"]
            or artifact.execution_ledger_sha256 != art_row["execution_ledger_sha256"]
            or predecl.revision != art_row["predeclaration_revision"]
            or predecl.plan_repository_path != art_row["predeclaration_plan_path"]
            or predecl.contract_sha256 != art_row["predeclaration_contract_sha256"]
            or artifact.plan.intended_use != art_row["intended_use"]
            or artifact.plan.gating_metrics[0].source_event_boundary != art_row["event_scope"]
        ):
            raise ValueError(f"packaged artifact metadata disagrees with attestation for {claim.claim_id!r}")

        facts = verified_artifact_facts.get(pkg_artifact_path)
        if facts is None:
            plan_file = resolve_repository_path(
                owner,
                art_row["plan_path"],
                field_name="packaged study plan path",
            )
            plan_bytes, _ = _read_unaliased(plan_file)
            if sha256(plan_bytes).hexdigest() != art_row["plan_bytes_sha256"]:
                raise ValueError(f"packaged study plan bytes drifted for {claim.claim_id!r}")
            plan_raw = load_yaml_unique(plan_bytes.decode("utf-8"))
            if not isinstance(plan_raw, Mapping):
                raise ValueError(f"packaged study plan is not a YAML mapping for {claim.claim_id!r}")
            loaded_plan = HistoricalStudyPlan.model_validate(plan_raw)
            if (
                loaded_plan.plan_repository_path != art_row["plan_path"]
                or loaded_plan.plan_sha256 != art_row["plan_sha256"]
                or loaded_plan.artifact_policy.predeclaration_revision != art_row["predeclaration_revision"]
                or predeclaration_contract_sha256(loaded_plan) != art_row["predeclaration_contract_sha256"]
            ):
                raise ValueError(f"packaged study plan contract drifted for {claim.claim_id!r}")

            plan_sources_sha = canonical_sha256(loaded_plan.sources)
            artifact_sources_sha = canonical_sha256(artifact.plan.sources)
            plan_source_ids = [source.source_id for source in loaded_plan.sources]
            if (
                plan_sources_sha != art_row["sources_sha256"]
                or artifact_sources_sha != art_row["sources_sha256"]
                or plan_source_ids != art_row["source_ids"]
            ):
                raise ValueError(f"packaged study source bindings drifted for {claim.claim_id!r}")

            scenario_file = resolve_repository_path(
                owner,
                loaded_plan.scenario_path,
                field_name="packaged scenario path",
            )
            plan_data_root = resolve_repository_path(
                owner,
                f"{loaded_plan.data_root}/.validation-anchor",
                field_name="packaged data_root",
                require_file=False,
            ).parent
            scenario_config = load_campaign_scenario_config(scenario_file)
            validate_historical_runtime_scope(loaded_plan, scenario_config, data_root=plan_data_root)

            live_inputs = _capture_live_production_inputs(
                owner,
                scenario_path=loaded_plan.scenario_path,
                data_root=loaded_plan.data_root,
                variant_id=loaded_plan.analysis.variant_id,
                calibration_patch=loaded_plan.analysis.calibration_patch,
                seed=loaded_plan.held_out_seeds[0],
                maximum_ticks=loaded_plan.maximum_ticks,
                expected_commit=identity.commit,
            )
            artifact_inputs = _artifact_production_inputs(artifact)
            if live_inputs != artifact_inputs or live_inputs != art_row["production_inputs"]:
                raise ValueError(f"packaged production inputs drifted for {claim.claim_id!r}")

            facts = artifact_facts(accepted.artifact_path, artifact)
            verified_artifact_facts[pkg_artifact_path] = facts

        checked[claim.claim_id] = claim_facts(claim, accepted, facts)

    # Recapture every verified boundary to reject TOCTOU tampering during checks.
    if _root_chain_state(pkg, owner) != root_state:
        raise ValueError("packaged root changed during attestation verification")
    recaptured_seen: set[tuple[int, int]] = set()
    recaptured_catalog = _catalog_state(catalog_dir, recaptured_seen)
    if (
        recaptured_catalog != catalog_state
        or _file_stamp(canonical_ledger.lstat(), canonical_ledger) != ledger_stamp
    ):
        raise ValueError("packaged catalog changed during attestation verification")
    recaptured_evidence = capture_packaged_evidence_manifest(
        owner,
        require_single_link=True,
        seen_inodes=recaptured_seen,
    )
    if recaptured_evidence != evidence_state:
        raise ValueError("packaged evidence changed during attestation verification")
    if _source_state(pkg, identity.artifact_layout) != sources:
        raise ValueError("packaged source files changed during attestation verification")
    _verify_source_manifest_bindings(
        pkg,
        identity,
        receipt_bytes,
        receipt["source_manifest_without_receipt_sha256"],
        recaptured_catalog,
        sources,
    )
    if (
        _read_unaliased(identity_path) != (identity_bytes, identity_stamp)
        or _read_unaliased(receipt_path) != (receipt_bytes, receipt_stamp)
    ):
        raise ValueError("packaged identity or attestation receipt changed during verification")
    if _root_chain_state(pkg, owner) != root_state:
        raise ValueError("packaged root changed at end of attestation verification")

    summary = PackagedAttestationVerification(
        revision=identity.commit,
        artifact_layout=identity.artifact_layout,
        source_manifest_sha256=identity.source_manifest_sha256,
        source_manifest_without_receipt_sha256=receipt["source_manifest_without_receipt_sha256"],
        catalog_sha256=catalog_digest.sha256,
        catalog_file_count=catalog_digest.file_count,
        evidence_manifest_sha256=evidence_state.manifest_sha256,
        evidence_file_count=len(evidence_state.files),
        ledger_bytes_sha256=ledger_bytes_sha,
        ledger_sha256=full_digest,
        projected_ledger_sha256=projected_digest,
        receipt_sha256=receipt["receipt_sha256"],
        accepted_claim_ids=tuple(checked),
    )
    return checked, summary


def verify_packaged_distribution(
    package_root: Path,
    *,
    expected_commit: str | None = None,
) -> PackagedAttestationVerification:
    """Standalone fail-closed verification entry point for a no-Git image or wheel."""
    from .claims import HistoricalClaimLedgerLoader

    pkg = _directory(package_root)
    identity = load_verified_build_identity(pkg)
    if expected_commit is not None:
        checked_commit = _commit(expected_commit, "expected_commit")
        if identity.commit != checked_commit:
            raise ValueError(
                f"packaged distribution commit {identity.commit!r} differs from expected {checked_commit!r}",
            )
    if find_application_root(pkg) != pkg:
        raise ValueError("package_root must be the exact root owning _build_identity.json")
    data_owner = _directory(pkg / _DATA_OWNER_RELATIVE[identity.artifact_layout])
    if _has_git_marker_between(pkg, data_owner):
        raise ValueError("packaged distribution must not contain a .git marker")

    ledger_path = data_owner / CANONICAL_LEDGER_RELATIVE_PATH
    loader = HistoricalClaimLedgerLoader(data_owner)
    if identity.artifact_layout == PYTHON_DISTRIBUTION_LAYOUT:
        ledger = loader.load_packaged_scenario_catalog(ledger_path)
    else:
        ledger = loader.load_scenario_catalog(ledger_path)

    has_accepted = any(claim.accepted_evidence is not None for claim in ledger.claims)
    receipt_path = pkg / ATTESTATION_RECEIPT_RELATIVE_PATH
    if has_accepted or receipt_path.exists() or receipt_path.is_symlink():
        _checked, verification = verify_packaged_evidence_attestation(pkg, data_owner, ledger, ledger_path)
        return verification

    ensure_empty_packaged_evidence_boundary(data_owner)
    catalog_dir = _directory(data_owner / "data")
    seen_inodes: set[tuple[int, int]] = set()
    catalog_state = _catalog_state(catalog_dir, seen_inodes)
    catalog_digest = catalog_manifest_digest(catalog_state.manifest)
    ledger_bytes, _ = _read_unaliased(ledger_path)
    raw_full = load_yaml_unique(ledger_bytes.decode("utf-8"))
    if not isinstance(raw_full, Mapping):
        raise ValueError("packaged ledger root must be a mapping")
    full_digest = canonical_sha256({k: v for k, v in raw_full.items() if k != "ledger_sha256"})
    projected_digest = HistoricalClaimLedgerLoader._package_projection(raw_full)["ledger_sha256"]
    return PackagedAttestationVerification(
        revision=identity.commit,
        artifact_layout=identity.artifact_layout,
        source_manifest_sha256=identity.source_manifest_sha256,
        source_manifest_without_receipt_sha256=identity.source_manifest_sha256,
        catalog_sha256=catalog_digest.sha256,
        catalog_file_count=catalog_digest.file_count,
        evidence_manifest_sha256=_evidence_manifest_sha256(()),
        evidence_file_count=0,
        ledger_bytes_sha256=sha256(ledger_bytes).hexdigest(),
        ledger_sha256=full_digest,
        projected_ledger_sha256=projected_digest,
        receipt_sha256="",
        accepted_claim_ids=(),
    )


__all__ = [
    "ATTESTATION_PURPOSE",
    "ATTESTATION_RECEIPT_RELATIVE_PATH",
    "ATTESTATION_SCHEMA_VERSION",
    "CANONICAL_LEDGER_RELATIVE_PATH",
    "IssuedPackagedAttestation",
    "PACKAGED_EVIDENCE_RELATIVE_DIR",
    "PackagedAttestationVerification",
    "PackagedEvidenceFile",
    "SDIST_ATTESTATION_FILENAME",
    "SDIST_ATTESTATION_PURPOSE",
    "capture_packaged_evidence_manifest",
    "ensure_empty_packaged_evidence_boundary",
    "issue_packaged_evidence_attestation",
    "parse_attestation_receipt",
    "resolve_packaged_attestation_root",
    "verify_packaged_distribution",
    "verify_packaged_evidence_attestation",
]
