"""Staged YAML parity controls. No fixture contains accepted evidence."""

from dataclasses import FrozenInstanceError, asdict
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from stochastic_warfare.application_paths import CATALOG_ROOT_ENV, catalog_resource_digest
from stochastic_warfare.validation.historical_backtest._verified_claims import CheckedLedgerInputs
from stochastic_warfare.validation.historical_backtest.claims import HistoricalClaimLedgerLoader
from stochastic_warfare.validation.historical_backtest.staged_catalog import StagedCatalogParity, inspect_staged_catalog
from tests.unit.validation.test_verified_claim_inputs import unsupported_ledger as unsupported_ledger


LEDGER = Path("validation/historical_claims.yaml")
OTHER = Path("validation/sample.yaml")


def _files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def staged_root(unsupported_ledger: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    source = unsupported_ledger.parent.parent
    (source / OTHER).write_bytes(b"value: 1\n")
    return shutil.copytree(source, tmp_path_factory.mktemp("staging") / "data")


@pytest.mark.test_evidence("behavioral_oracle")
def test_matching_yaml_reports_checked_digests_only(
    tmp_path: Path, staged_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Neither an unrelated staged file nor a pruned cache is a catalog subject.
    (staged_root / "stage-notes.txt").write_bytes(b"stage only\n")
    cache = staged_root / "terrain_cache"
    cache.mkdir()
    (cache / "derived.yaml").write_bytes(b"stage: only\n")
    monkeypatch.chdir(staged_root.parent)
    monkeypatch.setenv(CATALOG_ROOT_ENV, str(staged_root.parent / "absent"))

    data = tmp_path / "data"
    raw = (data / LEDGER).read_bytes()
    projected = HistoricalClaimLedgerLoader(tmp_path).load_packaged_scenario_catalog(data / LEDGER)
    catalog = catalog_resource_digest(data)
    before = _files(tmp_path), _files(staged_root)
    result = inspect_staged_catalog(repository_root=tmp_path, staged_catalog_root=staged_root)

    assert (_files(tmp_path), _files(staged_root)) == before
    assert isinstance(result, StagedCatalogParity)
    assert asdict(result) == {
        "ledger_bytes_sha256": sha256(raw).hexdigest(),
        "ledger_sha256": yaml.safe_load(raw)["ledger_sha256"],
        "projected_ledger_sha256": projected.ledger_sha256,
        "catalog_sha256": catalog.sha256,
        "catalog_file_count": 3,  # ledger, scenario, other YAML
        "checked_claim_count": 0,  # not the total ledger row count
    }
    assert not hasattr(result, "__dict__")
    with pytest.raises(FrozenInstanceError):
        result.checked_claim_count = 1


@pytest.mark.parametrize("change", ["raw-ledger", "other-yaml", "missing-yaml", "extra-yaml"])
def test_staged_manifest_drift_is_rejected(tmp_path: Path, staged_root: Path, change: str) -> None:
    if change == "raw-ledger":
        with (staged_root / LEDGER).open("ab") as stream:
            stream.write(b"\r\n")  # inert YAML; full and projected semantic digests are unchanged
    elif change == "other-yaml":
        (staged_root / OTHER).write_bytes(b"value: 2\n")  # valid YAML, same path and length
    elif change == "missing-yaml":
        (staged_root / OTHER).unlink()
    else:
        (staged_root / "extra.yaml").write_bytes(b"stage: only\n")

    with pytest.raises(ValueError, match=r"(?i)manifest|ledger.*bytes"):
        inspect_staged_catalog(tmp_path, staged_root)


@pytest.mark.parametrize("overlap", ["same-root", "stage-below-source", "stage-below-checkout", "source-below-stage"])
def test_catalog_roots_must_be_disjoint(tmp_path: Path, staged_root: Path, overlap: str) -> None:
    source = tmp_path / "data"
    if overlap == "same-root":
        stage = source
    elif overlap == "stage-below-source":
        # A copy inside a pruned directory would otherwise have the same manifest.
        stage = source / "terrain_cache/nested"
        stage.parent.mkdir()
        staged_root.rename(stage)
    elif overlap == "stage-below-checkout":
        stage = tmp_path / "build" / "data"
        stage.parent.mkdir()
        staged_root.rename(stage)
    else:
        stage = tmp_path

    with pytest.raises(ValueError, match="disjoint"):
        inspect_staged_catalog(tmp_path, stage)


@pytest.mark.parametrize("alias", ["staged-root", "directory", "yaml"])
def test_catalog_symlinks_are_not_independent_inputs(tmp_path: Path, staged_root: Path, alias: str) -> None:
    if alias == "staged-root":
        link = staged_root.with_name("alias")
        link.symlink_to(staged_root, target_is_directory=True)
        staged_root = link
    elif alias == "directory":
        (staged_root / "empty").mkdir()
        (staged_root / "alias").symlink_to("empty", target_is_directory=True)
    else:
        (staged_root / OTHER).unlink()
        (staged_root / OTHER).symlink_to(tmp_path / "data" / OTHER)

    with pytest.raises(ValueError, match="symlink"):
        inspect_staged_catalog(tmp_path, staged_root)


def test_staged_yaml_cannot_alias_a_source_file_by_inode(tmp_path: Path, staged_root: Path) -> None:
    entry = staged_root / OTHER
    entry.unlink()
    entry.hardlink_to(tmp_path / "data" / OTHER)
    with pytest.raises(ValueError, match="alias"):
        inspect_staged_catalog(tmp_path, staged_root)


def test_matching_catalog_cannot_substitute_for_fresh_repository_audit(tmp_path: Path, staged_root: Path) -> None:
    assert inspect_staged_catalog(tmp_path, staged_root).checked_claim_count == 0
    # The reviewed document is outside both catalogs and absent from the projection.
    (tmp_path / "docs/guide/synthetic.md").unlink()
    with pytest.raises(ValueError, match=r"digest_mismatches=.*docs\.synthetic\.disclosure"):
        inspect_staged_catalog(tmp_path, staged_root)


@pytest.mark.test_evidence("behavioral_oracle")
def test_catalog_must_bind_the_bytes_actually_audited(
    tmp_path: Path, staged_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep manifests identical and both YAML documents valid. Only the bytes
    # observed during the real audit differ, regardless of manifest scan order.
    ledger = tmp_path / "data" / LEDGER
    original = ledger.read_bytes()
    inspect_inputs = HistoricalClaimLedgerLoader.inspect_checked_inputs

    def inspect_transient_bytes(loader: HistoricalClaimLedgerLoader, path: str | Path) -> CheckedLedgerInputs:
        ledger.write_bytes(original + b"\n")
        try:
            return inspect_inputs(loader, path)
        finally:
            ledger.write_bytes(original)

    monkeypatch.setattr(HistoricalClaimLedgerLoader, "inspect_checked_inputs", inspect_transient_bytes)
    with pytest.raises(ValueError, match=r"(?i)ledger"):
        inspect_staged_catalog(tmp_path, staged_root)


@pytest.mark.parametrize("invalid", ["ledger-syntax", "ledger-date", "matching-invalid-member"])
def test_cli_reports_invalid_yaml_without_writing_checkout_bytecode(
    tmp_path: Path, staged_root: Path, tmp_path_factory: pytest.TempPathFactory, invalid: str,
) -> None:
    checkout = Path(__file__).resolve().parents[3]
    cache = tmp_path_factory.mktemp("cold-bytecode")
    if invalid == "matching-invalid-member":
        for catalog in (tmp_path / "data", staged_root):
            (catalog / OTHER).write_text("value: [\n", encoding="utf-8")
    else:
        (tmp_path / "data" / LEDGER).write_text(
            "claims: [\n" if invalid == "ledger-syntax" else "limitation: 2026-01-01\n",
            encoding="utf-8",
        )
    env = dict(os.environ, PYTHONPYCACHEPREFIX=str(cache))
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    result = subprocess.run(
        [sys.executable, str(checkout / "scripts/check_staged_claim_catalog.py"),
         "--repository-root", str(tmp_path), "--staged-catalog-root", str(staged_root)],
        capture_output=True, text=True, check=False, env=env,
    )
    assert result.returncode == 1
    assert not result.stdout
    assert result.stderr.startswith("catalog comparison failed:")
    assert "Traceback" not in result.stderr
    assert not list(cache.rglob("stochastic_warfare/**/*.pyc"))
