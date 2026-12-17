"""Public source enumeration versus sealed artifact checks, using only fabricated trees."""

import builtins
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from stochastic_warfare import application_paths, build_source
from stochastic_warfare.application_paths import ApplicationPaths, ApplicationResourceError, catalog_resource_manifest
from stochastic_warfare.build_source import (
    _is_checkout_build_input_path,
    validated_checkout_build_inputs,
    verify_sdist_input_manifest,
    write_sdist_input_manifest,
)
from stochastic_warfare.validation.historical_backtest.staged_catalog import inspect_staged_catalog
from tests.unit.validation.test_no_git_receipt import APP, WHEEL, _build, _verify
from tests.unit.validation.test_verified_claim_inputs import unsupported_ledger as unsupported_ledger


def _write(root: Path, relative: str, data: bytes = b"fixture: public\n") -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _forbid_private_io(monkeypatch: pytest.MonkeyPatch, *private_dirs: Path) -> None:
    """A filtered result is insufficient: even enumerating a reserved directory fails."""
    def guard(operation):
        def checked(path=".", *args, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                candidate = Path(os.fsdecode(path))
                if any(candidate.is_relative_to(private) for private in private_dirs):
                    pytest.fail(f"{operation.__name__} reached installation-private fixture state")
            return operation(path, *args, **kwargs)
        return checked

    for module, name in ((os, "scandir"), (os, "listdir"), (os, "open"), (builtins, "open"), (io, "open")):
        monkeypatch.setattr(module, name, guard(getattr(module, name)))


def _hook(root: Path):
    # Setuptools is build-only. Keep its outer command machinery out of this
    # synthetic control; the allowlist and stage verifier below are the real hook.
    path = root / "build_hooks.py"
    shutil.copyfile(Path(__file__).resolve().parents[3] / path.name, path)
    with patch.dict(sys.modules, {
        "setuptools.command.build_py": SimpleNamespace(build_py=object),
        "setuptools.command.sdist": SimpleNamespace(sdist=object),
    }), patch.object(sys, "path", sys.path.copy()):
        return runpy.run_path(str(path))


def test_source_walks_prune_private_directories_and_keep_public_yaml(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "data"
    # Include a dotfile with no stem and near misses for the private namespace.
    public = [".yaml", "ordinary.yaml", ".public/.hidden.yaml", "valid.replay-auth/file.yaml"]
    for name in public:
        _write(data, name)
    private = (data / ".example.db.replay-auth", data / "nested/.other.db.replay-audit")
    for directory in private:
        _write(directory, "nested/marker.yaml", b"fabricated: marker\n")
    cache = data / "nested/terrain_cache"
    _write(cache, "derived.yaml")
    _write(data, "not-yaml.txt")
    root_inputs = {"LICENSE.md", "README.md", "api/__init__.py", "stochastic_warfare/__init__.py", "pyproject.toml"}
    for name in root_inputs:
        _write(tmp_path, name, b"# synthetic\n")
    hook = _hook(tmp_path)

    _forbid_private_io(monkeypatch, *private, cache)
    manifest = catalog_resource_manifest(data)
    assert [entry.relative_path for entry in manifest] == public
    assert all(entry.sha256 == sha256(b"fixture: public\n").hexdigest() for entry in manifest)
    expected = root_inputs | {"build_hooks.py"} | {"data/" + name for name in public}
    assert set(validated_checkout_build_inputs(tmp_path)) == expected
    assert set(hook["_sdist_allowlist"]()) == expected
    assert all(_is_checkout_build_input_path(name) for name in expected)
    assert not any(_is_checkout_build_input_path((d / "nested/marker.yaml").relative_to(tmp_path).as_posix())
                   for d in private)


@pytest.mark.parametrize("invalid", ["private-directory-link", "yaml-link", "non-yaml-fifo"])
def test_source_pruning_does_not_relax_build_layout_validation(tmp_path: Path, invalid: str) -> None:
    data = tmp_path / "data"
    _write(data, "public/file.yaml")
    for name in ("LICENSE.md", "README.md", "api/__init__.py", "stochastic_warfare/__init__.py",
                 "pyproject.toml", "build_hooks.py"):
        _write(tmp_path, name)
    if invalid == "private-directory-link":
        (data / ".fixture.replay-auth").symlink_to("public", target_is_directory=True)
    elif invalid == "yaml-link":
        (data / "alias.yaml").symlink_to("public/file.yaml")
    else:
        os.mkfifo(data / "pipe.not-yaml")
    with pytest.raises(RuntimeError, match="symlink|special"):
        validated_checkout_build_inputs(tmp_path)
    if invalid != "non-yaml-fifo":
        with pytest.raises(ApplicationResourceError, match="symlink"):
            catalog_resource_manifest(data)


@pytest.mark.parametrize("tracked_in", ["HEAD", "index"])
def test_clean_git_selector_refuses_tracked_private_member_before_hashing(
    tmp_path: Path, monkeypatch, tracked_in: str,
) -> None:
    # Fabricated Git metadata only; do not create a revision or touch an index.
    private_path = b"data/nested/.synthetic.replay-auth/marker.yaml"
    def git(_root, args, **kwargs):
        if args[0] == "ls-tree":
            return b"100644 blob " + b"1" * 40 + b"\t" + private_path + b"\0" if tracked_in == "HEAD" else b""
        if args[0] == "ls-files" and tracked_in == "index":
            return b"H " + private_path + b"\0"
        pytest.fail(f"unexpected Git operation: {args[0]}")
    monkeypatch.setattr(build_source, "_run_git", git)
    with pytest.raises(RuntimeError, match="tracks a member of a private directory"):
        build_source._verify_clean_git_build_inputs(tmp_path, "fixture", ())


def test_lookup_does_not_select_a_scenario_from_a_private_era(tmp_path: Path) -> None:
    private = "eras/.fixture.replay-audit/scenarios/label/scenario.yaml"
    public = "eras/.public/scenarios/label/scenario.yaml"
    for name in (private, public):
        _write(tmp_path, name)
    paths = SimpleNamespace(catalog_root=tmp_path, scenario_root=tmp_path / "scenarios")
    assert ApplicationPaths.resolve_scenario(paths, "label") == tmp_path / public


@pytest.fixture
def empty_catalogs(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Replace only resource discovery; neither provider touches an installation."""
    base = tmp_path / "checkout/data"
    external = tmp_path / "external-catalog"
    for catalog in (base, external):
        for required in application_paths._REQUIRED_CATALOG_DIRECTORIES:
            (catalog / required).mkdir(parents=True, exist_ok=True)
    _write(base, "validation/historical_claims.yaml", b"# fixture receipt\n")
    monkeypatch.setattr(application_paths, "_packaged_catalog", lambda: None)
    monkeypatch.setattr(application_paths, "_checkout_catalog", lambda: (base.parent, base))
    return base, external


@pytest.mark.parametrize("owner", ["external", "base-with-external-override"])
def test_configured_database_cannot_be_a_catalog_yaml_input(
    empty_catalogs: tuple[Path, Path], owner: str, monkeypatch,
) -> None:
    base, external = empty_catalogs
    if owner == "external":
        db = external / "nested/labels.yaml"
        settings = {"database_path": db, "environment": {}}
    else:
        db = base / "nested/.yaml"  # endswith, not Path.suffix, defines membership
        settings = {"environment": {application_paths.DATABASE_PATH_ENV: "data/nested/.yaml"}}
    _forbid_private_io(monkeypatch, db)
    with pytest.raises(ApplicationResourceError, match="database.*catalog"):
        ApplicationPaths.discover(catalog_root=external, **settings)
    assert not db.parent.exists()


def test_non_catalog_database_layouts_are_unchanged(empty_catalogs: tuple[Path, Path]) -> None:
    base, external = empty_catalogs
    assert ApplicationPaths.discover(environment={}).database_path == base / "api_runs.db"
    outside = external.with_name(external.name + "-sibling") / "labels.yaml"
    for db in (outside, external / "custom.sqlite", ":memory:"):
        paths = ApplicationPaths.discover(catalog_root=external, database_path=db, environment={})
        assert paths.database_path == Path(db)
    assert not outside.parent.exists()


def test_staged_wheel_rejects_private_directory_without_entering_it(tmp_path: Path, monkeypatch) -> None:
    hook = _hook(tmp_path)
    source = tmp_path / "data"
    _write(source, ".public/name.yaml")
    expected = catalog_resource_manifest(source)
    destination = shutil.copytree(source, tmp_path / "wheel-stage")
    hook["_verify_staged_catalog"](destination, expected)
    private = destination / "extra/.synthetic.replay-audit"
    _write(private, "marker.txt")
    _forbid_private_io(monkeypatch, private)
    with pytest.raises(RuntimeError, match="private directory"):
        hook["_verify_staged_catalog"](destination, expected)


@pytest.mark.parametrize("declared", [False, True], ids=["extra-directory", "receipt-declared-member"])
@pytest.mark.parametrize("prefix", ["data/nested", "data/__pycache__", "fixture.egg-info/generated"])
@pytest.mark.test_evidence("behavioral_oracle")
def test_sealed_sdist_rejects_private_directory_without_opening_member(
    tmp_path: Path, declared: bool, prefix: str, monkeypatch,
) -> None:
    # A fixture receipt only, never an assertion about Git HEAD or release identity.
    revision = "f" * 40
    public = "data/public.yaml"
    _write(tmp_path, public)
    receipt = write_sdist_input_manifest(tmp_path, revision, [public])
    verify_sdist_input_manifest(tmp_path, revision)
    private = tmp_path / prefix / ".synthetic.replay-auth"
    _write(private, "marker.yaml")
    relative = (private / "marker.yaml").relative_to(tmp_path).as_posix()
    if declared:
        raw = json.loads(receipt.read_bytes())
        del raw["manifest_sha256"]
        raw["files"].insert(0, dict(raw["files"][0], path=relative))
        raw["manifest_sha256"] = sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        receipt.write_text(json.dumps(raw))
    _forbid_private_io(monkeypatch, private)
    with pytest.raises(RuntimeError, match="private directory"):
        verify_sdist_input_manifest(tmp_path, revision)
    with pytest.raises(RuntimeError, match="private directory"):
        write_sdist_input_manifest(tmp_path, revision, [public, relative] if declared else [public])


def test_sdist_receipt_checks_parent_directories_before_opening_listed_path(tmp_path: Path, monkeypatch) -> None:
    relative = "data/public/control.yaml"
    _write(tmp_path, relative)
    revision = "f" * 40
    write_sdist_input_manifest(tmp_path, revision, [relative])
    public = tmp_path / "data/public"
    private = tmp_path / "data/.fixture.replay-audit"
    public.rename(private)
    public.symlink_to(private.name, target_is_directory=True)
    _forbid_private_io(monkeypatch, private, public)
    with pytest.raises(RuntimeError, match="symlinks|private directory"):
        verify_sdist_input_manifest(tmp_path, revision)


@pytest.mark.parametrize("prefix", ["", "terrain_cache/nested"])
def test_source_parity_prunes_private_state_but_stage_and_package_reject_it(
    tmp_path: Path, tmp_path_factory, unsupported_ledger: Path, prefix: str, monkeypatch,
) -> None:
    from stochastic_warfare.validation.historical_backtest.claims import HistoricalClaimLedgerLoader

    data = tmp_path / "data"
    stage = shutil.copytree(data, tmp_path_factory.mktemp("catalog-stage") / "data")
    private = data / "fixtures/.synthetic.replay-auth"
    _write(private, "scenario.yaml", b"fabricated: marker\n")
    staged_private = stage / prefix / ".synthetic.replay-audit"
    staged_private.mkdir(parents=True)
    loader = HistoricalClaimLedgerLoader(tmp_path)
    _forbid_private_io(monkeypatch, private, staged_private)
    with pytest.raises(ValueError, match="private directory"):
        inspect_staged_catalog(tmp_path, stage)
    staged_private.rmdir()
    assert inspect_staged_catalog(tmp_path, stage).catalog_file_count == 2
    with pytest.raises(ValueError, match="private directory"):
        loader.load_packaged_scenario_catalog(unsupported_ledger)


@pytest.mark.parametrize("layout", [APP, WHEEL])
@pytest.mark.parametrize("prefix", ["sub", "terrain_cache/__pycache__"])
def test_no_git_check_rejects_private_state_instead_of_skipping_or_digesting_it(
    tmp_path: Path, layout: str, prefix: str, monkeypatch,
) -> None:
    package, pin = _build(tmp_path / "fixture", layout, nonempty=False)
    assert _verify(package, pin).claim_ids == ()
    private = package.data_owner / "data" / prefix / ".fixture.replay-audit"
    _write(private, "marker.txt")
    _forbid_private_io(monkeypatch, private)
    with pytest.raises(ValueError, match="private directory"):
        _verify(package, pin)


@pytest.mark.parametrize("subdir", ["", "child"])
def test_public_and_staged_catalog_reject_private_starting_root(
    tmp_path: Path, tmp_path_factory, unsupported_ledger: Path, subdir: str, monkeypatch,
) -> None:
    private = tmp_path_factory.mktemp("outside") / ".fixture.replay-audit"
    start = private / subdir
    _write(start, "label.yaml")
    _forbid_private_io(monkeypatch, private)
    with pytest.raises(ApplicationResourceError, match="private directory"):
        catalog_resource_manifest(start)
    with pytest.raises(ValueError, match="private directory"):
        inspect_staged_catalog(tmp_path, start)


def test_public_catalog_rejects_link_in_starting_root_ancestors(tmp_path: Path, monkeypatch) -> None:
    private = tmp_path / ".fixture.replay-auth"
    _write(private, "child/label.yaml")
    alias = tmp_path / "ordinary"
    alias.symlink_to(private, target_is_directory=True)
    _forbid_private_io(monkeypatch, private, alias)
    with pytest.raises(ApplicationResourceError, match="symlink"):
        catalog_resource_manifest(alias / "child")


def test_packaged_caller_ledger_is_checked_before_read(tmp_path: Path, monkeypatch) -> None:
    from stochastic_warfare.validation.historical_backtest.claims import HistoricalClaimLedgerLoader

    private = tmp_path / "data/validation/.fixture.replay-auth"
    _write(private, "ledger.yaml")
    _forbid_private_io(monkeypatch, private)
    loader = HistoricalClaimLedgerLoader(tmp_path)
    with pytest.raises(ValueError, match="private directory"):
        loader.load_packaged_scenario_catalog((private / "ledger.yaml").relative_to(tmp_path))


@pytest.mark.parametrize("branch", ["base", "era", "file"])
def test_named_lookup_rejects_catalog_links_before_following_them(tmp_path: Path, branch: str, monkeypatch) -> None:
    private = tmp_path / ".fixture.replay-auth"
    if branch == "base":
        alias = tmp_path / "scenarios"
        _write(private, "label/scenario.yaml")
        alias.symlink_to(private, target_is_directory=True)
    elif branch == "era":
        alias = tmp_path / "eras/public"
        alias.parent.mkdir()
        _write(private, "scenarios/label/scenario.yaml")
        alias.symlink_to(private, target_is_directory=True)
    else:
        alias = tmp_path / "scenarios/label/scenario.yaml"
        alias.parent.mkdir(parents=True)
        _write(private, "label.yaml")
        alias.symlink_to(private / "label.yaml")
    paths = SimpleNamespace(catalog_root=tmp_path, scenario_root=(tmp_path / "scenarios").resolve())
    _forbid_private_io(monkeypatch, private, alias)
    with pytest.raises(ApplicationResourceError, match="symlink"):
        ApplicationPaths.resolve_scenario(paths, "label")


def test_git_untracked_selection_prunes_private_but_keeps_unignored_public_extras(tmp_path: Path, monkeypatch) -> None:
    # No commits, index changes or global ignores. Exercise Git's directory
    # exclusion syntax, not just a mocked status response or Python selector.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    subprocess.run(("git", "-C", str(tmp_path), "init", "-q"), check=True)
    for parent in ("data/.one.replay-auth", "data/nested/.two.replay-audit"):
        _write(tmp_path, parent + "/marker.txt")
    assert not build_source._has_dirty_git_inputs(tmp_path)
    _write(tmp_path, "data/nested/.public/ordinary.txt")
    assert build_source._has_dirty_git_inputs(tmp_path)


@pytest.mark.parametrize("observed_at", ["path", "descriptor"])
def test_no_git_catalog_alias_rejected_before_payload_read(tmp_path: Path, observed_at: str, monkeypatch) -> None:
    package, pin = _build(tmp_path / "candidate", APP, nonempty=False)
    public = package.data_owner / "data/scenarios/fixture-s1/scenario.yaml"
    private = tmp_path / ".fixture.replay-audit"
    private.mkdir()
    (private / "label.yaml").hardlink_to(public)
    subject = public.lstat()
    read = os.read
    if observed_at == "descriptor":
        # A stale path observation must not override the real descriptor's
        # link count. No race or real private file is needed for this control.
        class EarlierMetadata:
            st_nlink = 1

            def __getattr__(self, field):
                return getattr(subject, field)

        lstat = Path.lstat
        monkeypatch.setattr(Path, "lstat", lambda p: EarlierMetadata() if p == public else lstat(p))

    def checked(fd, size):
        if os.path.samestat(subject, os.fstat(fd)):
            pytest.fail("no-Git verification read a multiply linked catalog subject")
        return read(fd, size)

    monkeypatch.setattr(os, "read", checked)
    _forbid_private_io(monkeypatch, private)
    with pytest.raises(ValueError, match="unaliased regular file"):
        _verify(package, pin)
