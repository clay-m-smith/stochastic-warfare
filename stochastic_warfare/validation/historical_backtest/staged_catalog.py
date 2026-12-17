"""Read-only YAML parity preflight for a repository and a separate staged data root."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from itertools import zip_longest
import os
from pathlib import Path
import stat

import yaml

from stochastic_warfare.application_paths import CatalogResourceFile, catalog_manifest_digest
from stochastic_warfare.build_identity import _read_regular_file
from stochastic_warfare.catalog_ownership import (
    contains_private_directory,
    is_private_catalog_directory,
    require_public_catalog_path,
)
from stochastic_warfare.core.strict_yaml import load_yaml_unique

from .claims import HistoricalClaimLedgerLoader


_LEDGER = "validation/historical_claims.yaml"


@dataclass(frozen=True, slots=True)
class StagedCatalogParity:
    """Checked input digests and counts, not a release or acceptance receipt."""

    ledger_bytes_sha256: str
    ledger_sha256: str
    projected_ledger_sha256: str
    catalog_sha256: str
    catalog_file_count: int
    checked_claim_count: int


def _directory(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"expected an absolute directory path without traversal: {path}")
    require_public_catalog_path(path, directory=True)
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError(f"not a directory: {path}")
    return path.resolve(strict=True)


def _capture(
    root: Path, seen: set[tuple[int, int]], *, sealed: bool, check_other_yaml: bool = False,
    captured_metadata: dict[str, os.stat_result] | None = None,
    require_single_link: bool = False,
) -> tuple[CatalogResourceFile, ...]:
    """Follow catalog_resource_manifest's ownership and order, without skipping scan errors."""
    entries: list[CatalogResourceFile] = []

    def visit(directory: Path) -> None:
        before = directory.lstat()
        if not stat.S_ISDIR(before.st_mode):
            raise ValueError(f"catalog directory is missing or a symlink: {directory}")
        identity = (before.st_dev, before.st_ino)
        if identity in seen:
            raise ValueError(f"catalog directories must be disjoint and unaliased: {directory}")
        seen.add(identity)

        children = []
        with os.scandir(directory) as scan:
            for entry in sorted(scan, key=lambda item: item.name):
                path = directory / entry.name
                if entry.is_dir():
                    if entry.is_symlink():
                        raise ValueError(f"catalog directory symlink: {path}")
                    if is_private_catalog_directory(entry.name):
                        if sealed:
                            raise ValueError("sealed catalog contains a private directory")
                        continue
                    if entry.name != "terrain_cache":
                        children.append(path)
                    elif sealed and contains_private_directory(path):
                        raise ValueError("sealed catalog contains a private directory")
                elif entry.name.endswith(".yaml"):
                    relative = path.relative_to(root).as_posix()
                    payload, metadata = _read_regular_file(
                        path, display_path=relative, require_single_link=require_single_link,
                    )
                    file_id = (metadata.st_dev, metadata.st_ino)
                    if file_id in seen:
                        raise ValueError(f"catalog file aliases another subject: {path}")
                    seen.add(file_id)
                    # The full source audit already parses the ledger and every
                    # scenario.yaml. Parse the remaining subjects on the staged
                    # pass only; equality of manifests binds those exact bytes.
                    if check_other_yaml and relative != _LEDGER and entry.name != "scenario.yaml":
                        try:
                            load_yaml_unique(payload.decode("utf-8"))
                        except (UnicodeError, yaml.YAMLError, ValueError, TypeError) as exc:
                            raise ValueError(f"invalid catalog YAML: {relative}") from exc
                    entries.append(CatalogResourceFile(relative, len(payload), sha256(payload).hexdigest()))
                    if captured_metadata is not None:
                        captured_metadata[relative] = metadata  # From the same stable descriptor read.
        for child in children:
            visit(child)

        after = directory.lstat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise ValueError(f"catalog directory changed during capture: {directory}")

    visit(_directory(root))
    return tuple(entries)


def inspect_staged_catalog(repository_root: Path, staged_catalog_root: Path) -> StagedCatalogParity:
    """Compare layout-owned YAML against a full repository audit, on quiescent local trees.

    This does not inspect the rest of a distribution, authenticate either root,
    or provide an atomic filesystem snapshot.
    """
    repository = _directory(repository_root)
    source = _directory(repository / "data")
    staged = _directory(staged_catalog_root)
    if repository.is_relative_to(staged) or staged.is_relative_to(repository):
        raise ValueError("repository and staging directories must be disjoint")

    seen: set[tuple[int, int]] = set()
    expected = _capture(source, seen, sealed=False)
    checked = HistoricalClaimLedgerLoader(repository).inspect_checked_inputs(source / _LEDGER)
    actual = _capture(staged, seen, check_other_yaml=True, sealed=True)
    for label, manifest in (("source", expected), ("staged", actual)):
        if not any(e.relative_path == _LEDGER and e.sha256 == checked.ledger_bytes_sha256 for e in manifest):
            raise ValueError(f"{label} catalog manifest does not match the audited ledger bytes")
    for wanted, found in zip_longest(expected, actual):
        if wanted != found:
            raise ValueError(f"staged catalog manifest mismatch: expected {wanted!r}, found {found!r}")
    if _capture(source, set(), sealed=False) != expected:
        raise ValueError("repository catalog manifest changed during staged comparison")

    digest = catalog_manifest_digest(expected)
    return StagedCatalogParity(
        ledger_bytes_sha256=checked.ledger_bytes_sha256,
        ledger_sha256=checked.ledger_sha256,
        projected_ledger_sha256=checked.projected_ledger_sha256,
        catalog_sha256=digest.sha256,
        catalog_file_count=digest.file_count,
        checked_claim_count=len(checked.claims),
    )
