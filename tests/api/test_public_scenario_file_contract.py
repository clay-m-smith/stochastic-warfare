"""Public scenario file admission, using only a tiny synthetic external catalog."""

from __future__ import annotations

import builtins
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import scenarios as catalog
from api.config import ApiSettings
from api.routers import meta, units
from api.routers import scenarios as router
from api.scenarios import invalidate_cache, scan_scenarios
from api.schemas import HistoricalValidationSummary
from stochastic_warfare.application_paths import ApplicationPaths, ApplicationResourceMode, HistoricalClaimAuditMode

pytestmark = pytest.mark.api

SOURCE = """\
name: Example
date: '2020-01-01'
duration_hours: 1
terrain: {width_m: 10, height_m: 10}
sides: [{side: first, units: []}, {side: second, units: []}]
"""


def _write(root: Path, name: str, text: str, *, era_dir: str | None = None) -> Path:
    base = root if era_dir is None else root / "eras" / era_dir
    path = base / "scenarios" / name / "scenario.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def public_api(tmp_path, monkeypatch):
    """Real routers and dependencies, no startup, archive, or claim-receipt I/O."""
    root = tmp_path / "external"
    (root / "scenarios").mkdir(parents=True)
    immutable = tmp_path / "application"
    paths = ApplicationPaths(
        mode=ApplicationResourceMode.EXTERNAL,
        application_root=immutable,
        catalog_root=root,
        scenario_root=root / "scenarios",
        historical_claims_path=immutable / "claims.yaml",
        historical_claim_audit_mode=HistoricalClaimAuditMode.REPOSITORY,
        database_path=Path(":memory:"),
        frontend_bundle=None,
        artifact_root=tmp_path / "unused",
    )
    summary = HistoricalValidationSummary(
        aggregate_disposition="unsupported", claims=[], accepted_claim_ids=[],
        current_engine_regression_evidence=False, ledger_sha256="0" * 64,
    )

    def load_ledger(app_root, receipt, mode):
        assert (app_root, receipt, mode) == (immutable, paths.historical_claims_path, paths.historical_claim_audit_mode)
        return SimpleNamespace(scenario_summary=lambda _path: summary)

    monkeypatch.setattr(router, "_load_historical_claim_ledger", load_ledger)
    app = FastAPI()
    app.include_router(router.router, prefix="/api")
    app.include_router(meta.router, prefix="/api")
    app.include_router(units.router, prefix="/api")
    app.state.settings = ApiSettings(data_dir=str(root), db_path=":memory:")
    app.state.application_paths = paths
    app.state.db = SimpleNamespace(conn=SimpleNamespace(execute=AsyncMock()))
    invalidate_cache()
    with TestClient(app) as client:
        yield root, client
    invalidate_cache()


@pytest.mark.parametrize(("era", "valid"), [(None, True), ("MoDeRn", True), ("unregistered_fixture", False)])
def test_authored_config_reaches_editor_and_validate(public_api, era, valid):
    root, client = public_api
    text = SOURCE.replace("first, units: []", "first, units: [{unit_type: box}, {unit_type: bag, count: 2}]")
    text += "weather: {note: keep}\ntick_duration_seconds: 1\n"
    if era is not None:
        text += f"era: {era}\n"
    expected = yaml.safe_load(text)
    _write(root, "sample", text + "documented_outcomes: {1: hidden}\nsources: [hidden]\n", era_dir="other")
    detail = client.get("/api/scenarios/sample")
    assert detail.status_code == 200
    payload = detail.json()
    assert set(payload) == {"name", "config", "force_summary", "historical_validation"}
    assert payload["name"] == "sample"
    assert payload["config"] == expected
    assert payload["force_summary"] == {
        "first": {"unit_count": 3, "unit_types": ["box", "bag"]},
        "second": {"unit_count": 0, "unit_types": []},
    }
    listing = client.get("/api/scenarios")
    assert listing.status_code == 200
    assert listing.json() == [{
        "name": "sample", "display_name": "Example", "era": era or "modern",
        "duration_hours": 1, "sides": ["first", "second"], "terrain_type": "",
        "has_ew": False, "has_cbrn": False, "has_escalation": False,
        "has_schools": False, "has_space": False, "has_dew": False,
        "historical_validation": payload["historical_validation"],
    }]
    validation = client.post("/api/scenarios/validate", json={"config": payload["config"]})
    assert validation.status_code == 200
    assert validation.json()["valid"] is valid


@pytest.mark.parametrize("text", [
    SOURCE + "era: WW1\nera: modern\n",
    SOURCE + 'weather_conditions: {labels: [{1: a, "1": b}]}\n',
    SOURCE + 'weather: {labels: [{1: a, "1": b}]}\n',
    SOURCE + "documented_outcomes: {hidden: .inf}\n",
    SOURCE + "unknown_root: false\n",
    SOURCE + "weather: !!bool unknown\n",
    SOURCE + 'weather: {note: "\\uD800"}\n',
    SOURCE + "weather: {note: !!binary SGk=}\n",
    SOURCE + "weather: {labels: !!set {one: null, two: null}}\n",
    SOURCE + "weather: {labels: !!pairs [{one: two}]}\n",
    "[]",
    "name: [",
])
def test_invalid_file_never_becomes_a_list_row_or_editor_draft(public_api, text):
    root, client = public_api
    _write(root, "bad", text)
    _write(root, "good", SOURCE)
    response = client.get("/api/scenarios/bad")
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid scenario source."}
    listing = client.get("/api/scenarios")
    assert listing.status_code == 200
    assert [r["name"] for r in listing.json()] == ["good"]


def test_changed_snapshot_replaces_warm_row_and_respects_name_priority(public_api):
    root, client = public_api
    valid = SOURCE + "era: WW1\n#ra: WW2\n"
    invalid = valid.replace("#ra:", "era:")
    repaired = valid.replace("WW1", "WW2")
    path = _write(root, "sample", valid, era_dir="a")
    _write(root, "sample", SOURCE, era_dir="b")
    _write(root, "good", SOURCE)
    stamp = path.stat().st_mtime_ns

    for text, era in [(valid, "WW1"), (invalid, None), (repaired, "WW2")]:
        assert len(text) == len(valid)
        path.write_text(text, encoding="utf-8")
        os.utime(path, ns=(stamp, stamp))
        listing = client.get("/api/scenarios")
        assert listing.status_code == 200
        rows = [(row["name"], row["era"]) for row in listing.json()]
        assert rows == [("good", "modern")] + ([("sample", era)] if era else [])
        detail = client.get("/api/scenarios/sample")
        if era:
            assert detail.status_code == 200
            assert detail.json()["config"]["era"] == era
        else:
            assert detail.status_code == 422

    path.unlink()
    assert "era" not in client.get("/api/scenarios/sample").json()["config"]
    assert [r["era"] for r in client.get("/api/scenarios").json()] == ["modern", "modern"]


def test_scan_root_is_part_of_identity(tmp_path):
    first, second = (tmp_path / n for n in ("one", "two"))
    for root in (first, second):
        _write(root, "sample", SOURCE)
        os.utime(root / "scenarios", ns=(1_000_000_000, 1_000_000_000))
    rows = scan_scenarios(first)
    assert scan_scenarios(first) is rows
    other_rows = scan_scenarios(second)
    assert Path(other_rows[0]["path"]).is_relative_to(second)
    assert scan_scenarios(second) is other_rows


def test_scan_reads_each_file_once_and_only_reparses_changed_bytes(tmp_path, monkeypatch):
    a = _write(tmp_path, "a", SOURCE)
    b = _write(tmp_path, "b", SOURCE + "era: modern\n")
    changed = SOURCE + "era: WW1\n"
    read, admit = Path.read_bytes, catalog.admit_public_scenario
    reads, admissions = [], []

    def read_snapshot(path):
        reads.append(path)
        content = read(path)
        if path == a:
            # Change the file AFTER capture, before the consumer parses it.
            a.write_text(changed, encoding="utf-8")
        return content

    def admit_snapshot(content):
        admissions.append(content)
        return admit(content)

    monkeypatch.setattr(Path, "read_bytes", read_snapshot)
    monkeypatch.setattr(catalog, "admit_public_scenario", admit_snapshot)
    before = scan_scenarios(tmp_path)
    assert "era" not in before[0]["config"]
    after = scan_scenarios(tmp_path)
    assert after[0]["config"]["era"] == "WW1"
    assert scan_scenarios(tmp_path) is after
    assert reads == [a, b] * 3
    assert admissions == [SOURCE.encode(), (SOURCE + "era: modern\n").encode(), changed.encode()]


def test_missing_and_unreadable_files_have_distinct_results(public_api):
    root, client = public_api
    _write(root, "good", SOURCE)
    _write(root, "unreadable", SOURCE, era_dir="shadowed")
    # A directory cannot be read as file bytes, including under a privileged test user.
    (root / "scenarios/unreadable/scenario.yaml").mkdir(parents=True)
    assert client.get("/api/scenarios/missing").status_code == 404
    unavailable = client.get("/api/scenarios/unreadable")
    assert unavailable.status_code == 500
    assert unavailable.json() == {"detail": "Unable to read scenario source."}
    assert [r["name"] for r in client.get("/api/scenarios").json()] == ["good"]


def test_ledger_errors_are_not_scenario_rejections(public_api, monkeypatch):
    root, client = public_api
    _write(root, "good", SOURCE)

    def unavailable(*_args):
        raise ValueError("synthetic ledger failure")

    monkeypatch.setattr(router, "_load_historical_claim_ledger", unavailable)
    for path in ["/api/scenarios", "/api/scenarios/good"]:
        with pytest.raises(ValueError, match="synthetic ledger failure"):
            client.get(path)


def test_temporal_metadata_has_iso_spelling_and_excluded_values_are_not_projected(public_api):
    root, client = public_api
    text = SOURCE + (
        "start_time: 2020-01-01T01:00:00+01:00\n"
        "weather: {day: 2020-01-01}\n"
        "sources: [{note: !!binary SGk=}]\n"
        "documented_outcomes: !!set {one: null}\n"
    )
    _write(root, "sample", text)
    assert [row["name"] for row in client.get("/api/scenarios").json()] == ["sample"]
    response = client.get("/api/scenarios/sample")
    assert response.status_code == 200
    config = response.json()["config"]
    assert config == {**yaml.safe_load(SOURCE), "start_time": "2020-01-01T01:00:00+01:00", "weather": {"day": "2020-01-01"}}
    assert client.post("/api/scenarios/validate", json={"config": config}).json()["valid"]


@pytest.mark.parametrize("failed", ["scenarios", "eras", "eras/other/scenarios"])
def test_incomplete_discovery_is_unavailable_after_warm_scan_then_recovers(public_api, failed):
    root, client = public_api
    _write(root, "base", SOURCE)
    _write(root, "other", SOURCE, era_dir="other")
    _write(root, "other", SOURCE + "era: WW1\n", era_dir="z-shadowed")

    def listed():
        return [row["name"] for row in client.get("/api/scenarios").json()]

    assert listed() == ["base", "other"]
    directory = root / failed
    saved = root.parent / "saved-directory"
    directory.rename(saved)
    directory.touch()  # existing but impossible to enumerate as a directory
    for endpoint in ("scenarios", "scenarios/other", "health", "health/ready"):
        response = client.get(f"/api/{endpoint}")
        assert response.status_code == 503
        assert response.json() == {"detail": "Catalog discovery unavailable."}
    if failed != "scenarios":
        assert client.get("/api/scenarios/base").status_code == 200
    assert client.get("/api/health/live").status_code == 200
    directory.unlink()
    saved.rename(directory)
    assert listed() == ["base", "other"]
    assert client.get("/api/health/ready").json()["scenario_count"] == 2


def test_missing_required_base_is_not_an_empty_catalog(public_api):
    root, client = public_api
    # A readable empty base and an absent optional eras directory are supported.
    assert client.get("/api/scenarios").json() == []
    (root / "scenarios").rmdir()
    response = client.get("/api/scenarios")
    assert response.status_code == 503
    assert response.json() == {"detail": "Catalog discovery unavailable."}


def test_unreadable_eras_directory_is_not_an_absent_optional_directory(public_api, monkeypatch):
    root, client = public_api
    _write(root, "good", SOURCE)
    eras = root / "eras"
    eras.mkdir()
    iterdir = Path.iterdir

    def denied(path):
        if path == eras:
            raise PermissionError("synthetic enumeration failure")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    response = client.get("/api/scenarios")
    assert response.status_code == 503
    assert response.json() == {"detail": "Catalog discovery unavailable."}
    assert client.get("/api/scenarios/good").status_code == 200


def test_discovery_does_not_enter_reserved_namespaces(public_api, monkeypatch):
    root, client = public_api
    _write(root, "good", SOURCE)
    _write(root, "visible", SOURCE, era_dir=".ordinary")
    _write(root, "hidden", SOURCE, era_dir=".fixture.replay-auth")
    _write(root, ".fixture.replay-audit", SOURCE)
    for rel in (
        "units/.ordinary/marker.yaml", "units/category/.fixture.replay-audit/hidden.yaml",
        "eras/.ordinary/units/other.yaml", "eras/.fixture.replay-auth/units/private.yaml",
    ):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"unit_type: {path.stem}\ncrew: [clerk]\n", encoding="utf-8")

    reserved = {".fixture.replay-auth", ".fixture.replay-audit"}
    violations = []

    def guard(owner, name, *, allow_boundary=False):
        original = getattr(owner, name)

        def checked(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                parts = Path(path).parts
                if not reserved.isdisjoint(parts[:-1] if allow_boundary else parts):
                    violations.append(name)
                    raise AssertionError("reserved catalog subtree accessed")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(owner, name, checked)

    guard(Path, "stat", allow_boundary=True)
    guard(Path, "iterdir")
    guard(os, "scandir")
    guard(Path, "open")
    guard(builtins, "open")
    assert [r["name"] for r in client.get("/api/scenarios").json()] == ["good", "visible"]
    assert client.get("/api/scenarios/hidden").status_code == 404
    response = client.get("/api/units")
    assert response.status_code == 200
    assert [(r["unit_type"], r["era"]) for r in response.json()] == [("marker", "modern"), ("other", ".ordinary")]
    marker = response.json()[0]
    assert (marker["category"], marker["crew_size"]) == (".ordinary", 1)
    assert client.get("/api/units/marker").json()["definition"] == {"unit_type": "marker", "crew": ["clerk"]}
    assert client.get("/api/units/private").status_code == 404
    # Even explicitly selecting a reserved directory must not enter it.
    client.app.state.settings.data_dir = str(root / "eras/.fixture.replay-auth")
    for endpoint in ("scenarios", "scenarios/missing", "units"):
        assert client.get(f"/api/{endpoint}").status_code == 503
    assert violations == []


def test_unit_cache_isolated_across_equal_mtime_roots(public_api):
    first, client = public_api
    second = first.parent / "second"
    for root in (first, second):
        units_dir = root / "units"
        units_dir.mkdir(parents=True)
        (units_dir / "record.yaml").write_text(f"unit_type: {root.name}\n", encoding="utf-8")
        os.utime(units_dir, ns=(1_000_000_000, 1_000_000_000))
        client.app.state.settings.data_dir = str(root)
        response = client.get("/api/units")
        assert response.status_code == 200
        assert [u["unit_type"] for u in response.json()] == [root.name]


def test_unknown_membership_is_not_a_known_unreadable_scenario(public_api, monkeypatch):
    root, client = public_api
    _write(root, "good", SOURCE)
    path = _write(root, "sample", SOURCE)
    _write(root, "sample", SOURCE, era_dir="lower")
    assert len(client.get("/api/scenarios").json()) == 2

    def deny_one(original):
        def denied(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError("synthetic unavailable file")
            return original(candidate, *args, **kwargs)
        return denied

    # Cannot even establish whether the candidate contains scenario.yaml.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", deny_one(Path.stat))
        for endpoint in ("scenarios", "scenarios/sample", "health", "health/ready"):
            response = client.get(f"/api/{endpoint}")
            assert response.status_code == 503
            assert response.json() == {"detail": "Catalog discovery unavailable."}
    # Membership is established; only that file's bytes are unreadable.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_one(Path.read_bytes))
        assert [row["name"] for row in client.get("/api/scenarios").json()] == ["good"]
        response = client.get("/api/scenarios/sample")
        assert response.status_code == 500
        assert response.json() == {"detail": "Unable to read scenario source."}
    assert [row["name"] for row in client.get("/api/scenarios").json()] == ["good", "sample"]


def test_ordinary_public_aliases_retain_collection_and_ledger_identity(public_api, monkeypatch):
    root, client = public_api
    outside = root.parent / "public"
    source = _write(outside, "sample", SOURCE + "era: WW1\n")
    row_link = root / "scenarios/alias"
    row_link.symlink_to(os.path.relpath(source.parent, row_link.parent), target_is_directory=True)
    units_dir = outside / "definitions"
    units_dir.mkdir()
    (units_dir / "entry.yaml").write_text("unit_type: marker\n", encoding="utf-8")
    (root / "units").symlink_to(units_dir, target_is_directory=True)
    selected = root.parent / "selected"
    selected.symlink_to(root, target_is_directory=True)
    client.app.state.settings.data_dir = str(selected)

    historical = router._historical_validation
    paths = []

    def record(ledger, path):
        paths.append(Path(path))
        return historical(ledger, path)

    monkeypatch.setattr(router, "_historical_validation", record)
    assert [r["name"] for r in client.get("/api/scenarios").json()] == ["alias"]
    assert client.get("/api/scenarios/alias").json()["config"]["era"] == "WW1"
    assert paths == [selected / "scenarios/alias/scenario.yaml"] * 2
    assert [r["unit_type"] for r in client.get("/api/units").json()] == ["marker"]
    assert client.get("/api/units/marker").json()["definition"] == {"unit_type": "marker"}
    assert Path(catalog.scan_units(selected)[0]["path"]) == selected / "units/entry.yaml"
    assert client.get("/api/health/ready").json()["unit_count"] == 1


def test_reserved_alias_targets_rejected_before_target_lookup(public_api, monkeypatch):
    root, client = public_api
    _write(root, "good", SOURCE)
    # Only symlink text: no protected directory or payload exists in this fixture.
    reserved = root.parent / ".fixture.replay-audit"
    hop = root / "hop"
    hop.symlink_to(reserved / "never-enter", target_is_directory=True)
    (root / "eras").mkdir()
    aliases = [root / "scenarios/omit", root / "eras/omit", root / "units"]
    for alias in aliases:
        alias.symlink_to(os.path.relpath(hop, alias.parent), target_is_directory=True)
    stat_call = Path.stat

    def guarded(path, *args, **kwargs):
        assert not path.is_relative_to(reserved), "looked up a reserved target"
        for alias in [*aliases, hop]:
            if path == alias:
                assert not kwargs.get("follow_symlinks", True), "followed unchecked target"
            else:
                assert not path.is_relative_to(alias), "looked up unchecked child"
        return stat_call(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guarded)
    assert [r["name"] for r in client.get("/api/scenarios").json()] == ["good"]
    assert client.get("/api/scenarios/omit").status_code == 404
    assert client.get("/api/units").json() == []
    client.app.state.settings.data_dir = str(hop)
    for suffix in ("scenarios", "scenarios/sample", "units", "health/ready"):
        response = client.get(f"/api/{suffix}")
        assert response.status_code == 503
        assert response.json() == {"detail": "Catalog discovery unavailable."}


def test_warm_unit_cache_rechecks_nested_enumeration_and_bytes(public_api, monkeypatch):
    root, client = public_api
    nested = root / "units/ordinary/records"
    nested.mkdir(parents=True)
    entry = nested / "sample.yaml"
    entry.write_text("unit_type: a\n", encoding="utf-8")
    assert [r["unit_type"] for r in client.get("/api/units").json()] == ["a"]
    scandir = os.scandir

    def denied(path):
        if Path(path) == nested:
            raise PermissionError("synthetic unavailable directory")
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", denied)
        for endpoint in ("units", "units/a", "health", "health/ready"):
            response = client.get(f"/api/{endpoint}")
            assert response.status_code == 503
            assert response.json() == {"detail": "Catalog discovery unavailable."}
    stamp = entry.stat().st_mtime_ns
    entry.write_text("unit_type: b\n", encoding="utf-8")
    os.utime(entry, ns=(stamp, stamp))
    assert [r["unit_type"] for r in client.get("/api/units").json()] == ["b"]
    assert client.get("/api/units/a").status_code == 404
    assert client.get("/api/units/b").json()["definition"] == {"unit_type": "b"}
    assert client.get("/api/health/ready").json()["unit_count"] == 1
