"""Check an explicitly pinned, synthetic fixture in a quiescent local tree.

This is neither a release signature nor a filesystem snapshot. No code from
the subject is loaded, and a successful check cannot promote ledger entries.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from stochastic_warfare.application_paths import CatalogResourceFile, catalog_manifest_digest
from stochastic_warfare.build_identity import (
    APPLICATION_TREE_LAYOUT,
    BUILD_IDENTITY_RELATIVE_PATH,
    BuildIdentity,
    PYTHON_DISTRIBUTION_LAYOUT,
    _iter_source_files,
    _read_regular_file,
    _reject_duplicate_json_keys,
    _reject_json_constant,
    _source_manifest_leaf,
    _validate_identity_payload,
    captured_source_manifest_sha256,
)

from .fixture_receipt import verify_receipt_claims
from .staged_catalog import _LEDGER, _capture, _directory


_RECEIPT = Path("stochastic_warfare/_claim_provenance.json")
_CATALOG = {
    APPLICATION_TREE_LAYOUT: Path("data"),
    PYTHON_DISTRIBUTION_LAYOUT: Path("stochastic_warfare/resources/data"),
}


@dataclass(frozen=True, slots=True)
class FixtureTrustAnchor:
    """Digest of the sealed identity bytes, provisioned by the fixture owner."""

    build_identity_sha256: str

    def __post_init__(self) -> None:
        digest = self.build_identity_sha256
        if type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("test anchor must be a lowercase SHA-256 digest")


@dataclass(frozen=True, slots=True)
class FixtureReceiptCheck:
    revision: str
    artifact_layout: str
    source_manifest_sha256: str
    catalog_sha256: str
    claim_ids: tuple[str, ...]


def _stamp(meta: os.stat_result) -> tuple[int, ...]:
    # atime can change as a consequence of our own reads.
    return (meta.st_dev, meta.st_ino, meta.st_mode, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)


def _file_stamp(meta: os.stat_result, path: Path) -> tuple[int, ...]:
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        raise ValueError(f"fixture requires an unaliased regular file: {path}")
    return _stamp(meta)


def _read(path: Path) -> tuple[bytes, tuple[int, ...]]:
    data, meta = _read_regular_file(path, display_path=str(path), require_single_link=True)
    return data, _file_stamp(meta, path)


def _root_state(root: Path) -> tuple[tuple[int, ...], ...]:
    if not isinstance(root, Path) or _directory(root) != root:
        raise ValueError("expected a lexical absolute fixture directory")
    chain = []
    for path in (*reversed(root.parents), root):
        try:
            (path / ".git").lstat()  # Includes dangling links and worktree marker files.
        except FileNotFoundError:
            pass
        else:
            raise ValueError("fixture must have no .git marker in root or ancestors")
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode):
            raise ValueError(f"invalid fixture root component: {path}")
        # Unrelated siblings of the fixture (e.g., under /tmp) may change.
        chain.append(_stamp(meta) if path == root else (meta.st_dev, meta.st_ino))
    chain.append(_stamp(_directory(root / _RECEIPT.parent).lstat()))
    return tuple(chain)


def _source_state(root: Path, layout: str) -> dict[str, tuple[int, ...]]:
    """Reject invalid source membership and aliases before reading source content."""
    files = {
        relative: _file_stamp(path.lstat(), path) for path, relative in _iter_source_files(root, artifact_layout=layout)
    }
    if _RECEIPT.as_posix() not in files:
        raise ValueError("fixture receipt is not an owned source manifest member")
    if len({stamp[:2] for stamp in files.values()}) != len(files):
        raise ValueError("fixture source paths alias another member")
    return files


@dataclass(frozen=True, slots=True)
class _CatalogCapture:
    manifest: tuple[CatalogResourceFile, ...]
    identities: set[tuple[int, int]]
    members: dict[Path, tuple[CatalogResourceFile, tuple[int, ...]]]


def _catalog_state(root: Path) -> _CatalogCapture:
    seen: set[tuple[int, int]] = set()
    metadata: dict[str, os.stat_result] = {}
    manifest = _capture(root, seen, captured_metadata=metadata, sealed=True, require_single_link=True)
    members = {}
    for entry in manifest:
        path = root / entry.relative_path
        stamp = _file_stamp(metadata[entry.relative_path], path)
        if _file_stamp(path.lstat(), path) != stamp:
            raise ValueError(f"catalog member changed after capture: {path}")
        members[path] = entry, stamp
    return _CatalogCapture(manifest, seen, members)


def _check_receipt_member(
    root: Path,
    pinned: BuildIdentity,
    receipt: bytes,
    catalog: _CatalogCapture,
    sources: dict[str, tuple[int, ...]],
) -> None:
    """Check the receipt and source digest on the same canonical source leaves."""
    manifest = []
    for path, relative in _iter_source_files(root, artifact_layout=pinned.artifact_layout):
        member = catalog.members.get(path)
        if member is None:
            payload, meta = _read_regular_file(path, display_path=relative, require_single_link=True)
            stamp = _file_stamp(meta, path)
            size, digest = len(payload), sha256(payload).hexdigest()
        else:
            # Only the wheel layout overlaps. Recheck the source path, including
            # link count and mode, against this round's measured descriptor.
            entry, measured = member
            meta = path.lstat()
            stamp = _file_stamp(meta, path)
            if stamp != measured:
                raise ValueError(f"catalog member changed before source capture: {path}")
            size, digest = entry.size, entry.sha256
        if stamp != sources.get(relative):
            raise ValueError(f"fixture source member changed during manifest capture: {path}")
        manifest.append(_source_manifest_leaf(relative, meta, size=size, sha256=digest))
    if len(manifest) != len(sources):
        raise ValueError("fixture source manifest members changed during capture")
    if captured_source_manifest_sha256(tuple(manifest)) != pinned.source_manifest_sha256:
        raise ValueError("fixture source manifest differs from the pinned digest")
    leaf = next((item for item in manifest if item["path"] == _RECEIPT.as_posix()), None)
    if leaf is None or (leaf["size"], leaf["sha256"]) != (len(receipt), sha256(receipt).hexdigest()):
        raise ValueError("fixture source manifest does not bind receipt bytes")


def verify_fixture_receipt(package_root: Path, *, test_anchor: FixtureTrustAnchor) -> FixtureReceiptCheck:
    """Check the supplied root only; the caller must pin the identity separately."""
    if type(test_anchor) is not FixtureTrustAnchor:
        raise ValueError("an explicit FixtureTrustAnchor is required")
    root_state = _root_state(package_root)
    identity_path = package_root / BUILD_IDENTITY_RELATIVE_PATH
    receipt_path = package_root / _RECEIPT
    identity_bytes, identity_stamp = _read(identity_path)
    if sha256(identity_bytes).hexdigest() != test_anchor.build_identity_sha256:
        raise ValueError("fixture build identity does not match the test anchor")
    # Use the pinned layout for membership; do not infer it from candidate
    # directories or let the build loader fall back to a containing package.
    pinned = _validate_identity_payload(
        json.loads(
            identity_bytes.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
    )
    receipt_bytes, receipt_stamp = _read(receipt_path)
    sources = _source_state(package_root, pinned.artifact_layout)
    if sources[_RECEIPT.as_posix()] != receipt_stamp:
        raise ValueError("fixture receipt changed before manifest verification")
    catalog = _directory(package_root / _CATALOG[pinned.artifact_layout])
    catalog_state = _catalog_state(catalog)
    manifest = catalog_state.manifest
    ledger_path = catalog / _LEDGER
    ledger_bytes, ledger_stamp = _read(ledger_path)
    if CatalogResourceFile(_LEDGER, len(ledger_bytes), sha256(ledger_bytes).hexdigest()) not in manifest:
        raise ValueError("catalog manifest does not bind the supplied ledger bytes")
    digest = catalog_manifest_digest(manifest)

    _check_receipt_member(package_root, pinned, receipt_bytes, catalog_state, sources)
    claim_ids = verify_receipt_claims(
        receipt_bytes,
        layout=pinned.artifact_layout,
        commit=pinned.commit,
        catalog_sha256=digest.sha256,
        catalog_file_count=digest.file_count,
        ledger_bytes=ledger_bytes,
        catalog_root=catalog,
        catalog_scenarios=tuple(
            "data/" + entry.relative_path for entry in manifest if Path(entry.relative_path).name == "scenario.yaml"
        ),
    )

    # The claim checker reads catalog subjects. Bracket that read with one
    # recapture of each manifest, without resolving an enclosing application.
    if _root_state(package_root) != root_state:
        raise ValueError("fixture root changed during claim verification")
    recaptured = _catalog_state(catalog)
    if recaptured != catalog_state or _file_stamp(ledger_path.lstat(), ledger_path) != ledger_stamp:
        raise ValueError("fixture catalog changed during claim verification")
    if _source_state(package_root, pinned.artifact_layout) != sources:
        raise ValueError("fixture source manifest members changed during verification")
    _check_receipt_member(package_root, pinned, receipt_bytes, recaptured, sources)
    if _read(identity_path) != (identity_bytes, identity_stamp) or _read(receipt_path) != (
        receipt_bytes,
        receipt_stamp,
    ):
        raise ValueError("fixture identity or receipt changed during verification")
    if _root_state(package_root) != root_state:
        raise ValueError("fixture root changed during verification")
    return FixtureReceiptCheck(
        pinned.commit,
        pinned.artifact_layout,
        pinned.source_manifest_sha256,
        digest.sha256,
        claim_ids,
    )
