"""Deterministic setuptools hooks for distributable application artifacts.

The repository keeps one authoritative catalog under ``data/``.  Wheel builds
copy that catalog into the package resource namespace; no generated copy is
tracked in the checkout.  Source distributions use an explicit file allowlist
and carry the resolved source revision so a wheel can be rebuilt without Git.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

PROJECT_ROOT = Path(os.path.abspath(__file__)).parent
if os.fspath(PROJECT_ROOT) not in sys.path:
    # Setuptools loads configured command classes by file location, so an
    # isolated backend does not necessarily expose the project root on
    # sys.path while importing this hook.
    sys.path.insert(0, os.fspath(PROJECT_ROOT))

from stochastic_warfare.application_paths import (
    CatalogResourceFile,
    catalog_manifest_digest,
    catalog_resource_manifest,
)
from stochastic_warfare.build_identity import (
    PYTHON_DISTRIBUTION_LAYOUT,
    _read_regular_file,
    application_source_manifest_sha256,
    write_build_identity,
)
from stochastic_warfare.build_source import (
    SDIST_ATTESTATION_FILENAME,
    SDIST_GENERATED_INPUT_FILES,
    SOURCE_REVISION_FILENAME,
    emit_wheel_attestation_from_sdist,
    has_sdist_source_receipt_markers,
    ledger_declares_accepted_evidence,
    packaged_evidence_files,
    prepare_clean_wheel_build_root,
    resolve_source_revision,
    validated_checkout_build_inputs,
    write_sdist_input_manifest,
)
from stochastic_warfare.catalog_ownership import (
    in_private_catalog_directory, is_private_catalog_directory, require_public_catalog_path,
)

_CLAIM_PROVENANCE_RELATIVE = "stochastic_warfare/_claim_provenance.json"


def _source_revision() -> str:
    return resolve_source_revision(PROJECT_ROOT)


def _sdist_allowlist() -> list[str]:
    return list(validated_checkout_build_inputs(PROJECT_ROOT))


def _resolve_issuer_python() -> Path:
    """Locate a Python interpreter with project runtime dependencies for build-time attestation."""
    candidates: list[Path] = []
    for venv_root in (
        PROJECT_ROOT / ".venv",
        *(
            [Path(os.environ["VIRTUAL_ENV"])]
            if os.environ.get("VIRTUAL_ENV")
            else []
        ),
    ):
        for rel in ("bin/python", "Scripts/python.exe"):
            candidate = venv_root / rel
            if candidate.is_file():
                candidates.append(candidate)
    candidates.append(Path(sys.executable))

    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        probe = subprocess.run(
            [os.fspath(candidate), "-B", "-c", "import pydantic, yaml, numpy"],
            check=False,
            capture_output=True,
        )
        if probe.returncode == 0:
            return candidate
    raise RuntimeError(
        "cannot locate a Python interpreter with runtime dependencies to issue packaged evidence attestation",
    )


def _issue_checkout_attestation(
    staged_root: Path,
    revision: str,
    *,
    artifact_layout: str,
) -> None:
    issuer_script = PROJECT_ROOT / "scripts/issue_packaged_evidence_attestation.py"
    if not issuer_script.is_file():
        raise RuntimeError(f"attestation issuer script is missing: {issuer_script}")
    python = _resolve_issuer_python()
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.fspath(PROJECT_ROOT)
    command = [
        os.fspath(python),
        "-B",
        os.fspath(issuer_script),
        "--repository-root",
        os.fspath(PROJECT_ROOT),
        "--staged-root",
        os.fspath(staged_root),
        "--expected-commit",
        revision,
        "--artifact-layout",
        artifact_layout,
        "--no-write-identity",
        "--no-self-verify",
    ]
    completed = subprocess.run(command, env=env, check=False, capture_output=True, text=True)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "non-zero exit"
        raise RuntimeError(f"build-time packaged evidence attestation failed: {detail}")


def _verify_staged_catalog(
    destination: Path,
    expected: tuple[CatalogResourceFile, ...],
    expected_evidence: tuple[tuple[str, int, str], ...] = (),
) -> None:
    """Check the entire copy, including unexpected files in source-excluded directories."""
    try:
        require_public_catalog_path(destination, directory=True)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    if any(in_private_catalog_directory(PurePosixPath(entry.relative_path)) for entry in expected):
        raise RuntimeError("staged catalog manifest names a private directory member")
    pending: dict[str, tuple[int, str]] = {
        entry.relative_path: (entry.size, entry.sha256) for entry in expected
    }
    for relative, size, digest in expected_evidence:
        if relative in pending:
            raise RuntimeError(f"duplicate staged resource path: {relative!r}")
        pending[relative] = (size, digest)

    def fail_scan(error: OSError) -> None:
        raise RuntimeError(f"cannot enumerate staged catalog: {error}") from error

    for directory, child_directories, filenames in destination.walk(on_error=fail_scan):
        if any(is_private_catalog_directory(name) for name in child_directories):
            raise RuntimeError("staged catalog contains a private directory")
        for name in filenames:
            path = directory / name
            relative = path.relative_to(destination).as_posix()
            expected_entry = pending.pop(relative, None)
            if expected_entry is None:
                raise RuntimeError(f"unexpected staged catalog file: {relative!r}")
            expected_size, expected_sha256 = expected_entry
            payload, _metadata = _read_regular_file(path, display_path=relative)
            if len(payload) != expected_size or hashlib.sha256(payload).hexdigest() != expected_sha256:
                raise RuntimeError(f"staged catalog file differs from source: {relative!r}")
    if pending:
        raise RuntimeError(f"missing staged catalog file: {min(pending)!r}")


class CatalogBuildPy(build_py):
    """Stage the authoritative catalog and artifact identity into a wheel."""

    def run(self) -> None:
        if getattr(self, "editable_mode", False):
            # Editable installs execute directly from the checkout, where
            # ApplicationPaths and runtime Git provenance own resources and
            # identity.  Setuptools supplies an external temporary build_lib
            # for PEP 660 and no distributable artifact is produced here.
            super().run()
            return
        revision = _source_revision()
        build_root = prepare_clean_wheel_build_root(PROJECT_ROOT, Path(self.build_lib))
        super().run()
        destination = build_root / "stochastic_warfare/resources/data"
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        catalog = catalog_resource_manifest(PROJECT_ROOT / "data")
        for entry in catalog:
            source = PROJECT_ROOT / "data" / entry.relative_path
            target = destination / entry.relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        evidence = packaged_evidence_files(PROJECT_ROOT / "data")
        for relative, _size, _digest in evidence:
            source = PROJECT_ROOT / "data" / relative
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        from_sdist = has_sdist_source_receipt_markers(PROJECT_ROOT)
        if not from_sdist and _source_revision() != revision:
            raise RuntimeError("source revision changed during wheel staging")
        _verify_staged_catalog(destination, catalog, expected_evidence=evidence)

        needs_attestation = ledger_declares_accepted_evidence(PROJECT_ROOT / "data")
        has_sdist_attestation = (PROJECT_ROOT / SDIST_ATTESTATION_FILENAME).is_file()
        if evidence and not needs_attestation:
            raise RuntimeError("packaged evidence files exist for a ledger with zero accepted claims")
        if needs_attestation or has_sdist_attestation:
            if from_sdist:
                if not has_sdist_attestation:
                    raise RuntimeError(
                        f"sdist with accepted claims is missing {SDIST_ATTESTATION_FILENAME}",
                    )
                catalog_digest = catalog_manifest_digest(catalog)
                without_receipt = application_source_manifest_sha256(
                    build_root,
                    artifact_layout=PYTHON_DISTRIBUTION_LAYOUT,
                    exclude_relative_paths=frozenset({_CLAIM_PROVENANCE_RELATIVE}),
                )
                emit_wheel_attestation_from_sdist(
                    PROJECT_ROOT,
                    build_root,
                    revision,
                    catalog_sha256=catalog_digest.sha256,
                    catalog_file_count=catalog_digest.file_count,
                    source_manifest_without_receipt_sha256=without_receipt,
                )
            else:
                with tempfile.TemporaryDirectory(prefix="sw-wheel-attest-") as tmpdir:
                    staged_copy = Path(tmpdir) / "wheel-root"
                    shutil.copytree(
                        build_root,
                        staged_copy,
                        copy_function=shutil.copy2,
                    )
                    _issue_checkout_attestation(
                        staged_copy,
                        revision,
                        artifact_layout=PYTHON_DISTRIBUTION_LAYOUT,
                    )
                    shutil.copy2(
                        staged_copy / _CLAIM_PROVENANCE_RELATIVE,
                        build_root / _CLAIM_PROVENANCE_RELATIVE,
                    )

        write_build_identity(
            build_root,
            revision,
            artifact_layout=PYTHON_DISTRIBUTION_LAYOUT,
        )


class AllowlistedSdist(sdist):
    """Build an sdist containing only Python source and required catalog data."""

    def make_distribution(self) -> None:
        # Modern setuptools obtains its sdist file list from egg_info and does
        # not call sdist.get_file_list().  Replace it at the last stable seam,
        # immediately before the release tree is created.
        self.filelist.files[:] = _sdist_allowlist()
        self.filelist.sort()
        self.filelist.remove_duplicates()
        super().make_distribution()

    def make_release_tree(self, base_dir: str, files: list[str]) -> None:
        revision = _source_revision()
        evidence = packaged_evidence_files(PROJECT_ROOT / "data")
        needs_attestation = ledger_declares_accepted_evidence(PROJECT_ROOT / "data")
        if evidence and not needs_attestation:
            raise RuntimeError("packaged evidence files exist for a ledger with zero accepted claims")

        sdist_attestation_bytes: bytes | None = None
        if needs_attestation:
            # Issue before setuptools creates the untracked release tree in PROJECT_ROOT,
            # using a disjoint temporary directory with unaliased copies.
            catalog = catalog_resource_manifest(PROJECT_ROOT / "data")
            with tempfile.TemporaryDirectory(prefix="sw-sdist-attest-") as tmpdir:
                staged_sdist = Path(tmpdir) / "sdist-root"
                staged_data = staged_sdist / "data"
                staged_data.mkdir(parents=True)
                for entry in catalog:
                    source = PROJECT_ROOT / "data" / entry.relative_path
                    target = staged_data / entry.relative_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                for relative, _size, _digest in evidence:
                    source = PROJECT_ROOT / "data" / relative
                    target = staged_data / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                _issue_checkout_attestation(
                    staged_sdist,
                    revision,
                    artifact_layout="sdist",
                )
                sdist_attestation_bytes = (staged_sdist / SDIST_ATTESTATION_FILENAME).read_bytes()

        super().make_release_tree(base_dir, files)
        release_root = Path(base_dir)
        revision_path = release_root / SOURCE_REVISION_FILENAME
        revision_path.write_text(revision + "\n", encoding="utf-8")
        if sdist_attestation_bytes is not None:
            (release_root / SDIST_ATTESTATION_FILENAME).write_bytes(sdist_attestation_bytes)

        manifest_inputs = list(files)
        manifest_inputs.extend(
            name
            for name in SDIST_GENERATED_INPUT_FILES
            if (release_root / name).is_file()
        )
        write_sdist_input_manifest(
            release_root,
            revision,
            manifest_inputs,
        )
