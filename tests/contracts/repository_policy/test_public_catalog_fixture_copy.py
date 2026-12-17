"""Synthetic checkout fixtures must never acquire installation-local state."""

import builtins
import io
import os
from pathlib import Path

import pytest

from tests.catalog_fixture_support import copy_public_catalog


def _write(root: Path, relative: str, payload: bytes) -> None:
    path = root / relative
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_bytes(payload)


def _guard_source_io(
    patch: pytest.MonkeyPatch,
    source: Path,
    *,
    readable: set[str],
    excluded_dirs: tuple[Path, ...] = (),
) -> None:
    def guard(original, *, listing):
        def checked(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                candidate = Path(path)
                if candidate.is_relative_to(source):
                    if listing:
                        assert not any(candidate.is_relative_to(excluded) for excluded in excluded_dirs)
                    else:
                        assert candidate.relative_to(source).as_posix() in readable
            return original(path, *args, **kwargs)

        return checked

    for module, name in ((os, "scandir"), (os, "listdir"), (os, "open"), (io, "open"), (builtins, "open")):
        patch.setattr(module, name, guard(getattr(module, name), listing=name in {"scandir", "listdir"}))


@pytest.mark.test_evidence("behavioral_oracle")
def test_fixture_copy_only_opens_public_yaml_and_skips_private_trees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, destination = tmp_path / "data", tmp_path / "copy"
    public = {
        ".draft.yaml": b"a: 1\r\n",
        ".ordinary/local input.yaml": b"# local edit\n",
        "units/.near.replay-auth-extra/example.yaml": b"label: caf\xc3\xa9",
    }
    excluded_dirs = (
        source / ".test.db.replay-auth",
        source / "units/.other.db.replay-audit",
        source / "terrain_cache",
    )
    for relative, payload in public.items():
        _write(source, relative, payload)
    for directory in excluded_dirs:
        _write(directory, "nested/marker.yaml", b"synthetic only\n")
    for relative in ("run.db", "run.db-wal", "run.db-shm", "run.sqlite3", "local/notes.txt", "draft.yml"):
        _write(source, relative, b"not catalog input\n")
    (source / "logistics/supply_items").mkdir(parents=True)
    (source / "scenarios").mkdir()

    _guard_source_io(monkeypatch, source, readable=set(public), excluded_dirs=excluded_dirs)
    copy_public_catalog(source, destination)

    files = {p.relative_to(destination).as_posix(): p.read_bytes() for p in destination.rglob("*") if p.is_file()}
    assert files == public
    assert {p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_dir()} == {
        ".ordinary",
        "units",
        "units/.near.replay-auth-extra",
        "logistics",
        "logistics/supply_items",
        "scenarios",
    }


@pytest.mark.parametrize("kind", ["file-link", "directory-link", "hard-link", "fifo"])
def test_fixture_copy_refuses_unsafe_public_members(tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "data"
    source.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_bytes(b"synthetic only\n")
    member = source / "member.yaml"
    if kind == "file-link":
        member.symlink_to(outside)
    elif kind == "directory-link":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (source / "alias").symlink_to(elsewhere, target_is_directory=True)
    elif kind == "hard-link":
        member.hardlink_to(outside)
    else:
        os.mkfifo(member)

    destination = tmp_path / "copy"
    _guard_source_io(monkeypatch, source, readable=set(), excluded_dirs=(source / "alias",))
    with pytest.raises(ValueError, match="symlink|regular file|unaliased file"):
        copy_public_catalog(source, destination)
    assert not (destination / member.name).exists()


def test_fixture_subset_only_reads_selected_members(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, destination = tmp_path / "data", tmp_path / "copy"
    for name in ("scenarios/local/scenario.yaml", "units/other.yaml", "validation/ledger.yaml"):
        _write(source, name, b"selected by path\n")
    expected = {"scenarios/local/scenario.yaml", "validation/ledger.yaml"}
    _guard_source_io(monkeypatch, source, readable=expected)
    copy_public_catalog(
        source,
        destination,
        include=lambda relative: relative.name in {"scenario.yaml", "ledger.yaml"},
    )
    assert {p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()} == expected
    assert not (destination / "units").exists()


@pytest.mark.test_evidence("behavioral_oracle")
def test_repository_input_fixture_uses_public_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercise the actual fixture ingress, without constructing a study or Git repo.
    from tests.unit.validation import test_historical_acceptance as acceptance

    checkout, destination = tmp_path / "checkout", tmp_path / "repo"
    for relative in (
        "stochastic_warfare/__init__.py",
        "api/__init__.py",
        "scripts/run_historical_backtest.py",
        "pyproject.toml",
        "uv.lock",
        "data/.opaque.db.replay-audit/synthetic-marker.yaml",
        "data/run.db-wal",
    ):
        _write(checkout, relative, b"synthetic\n")
    _write(checkout, "data/catalog.yaml", b"label: public\r\n")
    monkeypatch.setattr(acceptance, "ROOT", checkout)
    acceptance._copy_repository_inputs(destination)

    assert list((destination / "data").iterdir()) == [destination / "data/catalog.yaml"]
    assert (destination / "data/catalog.yaml").read_bytes() == b"label: public\r\n"
