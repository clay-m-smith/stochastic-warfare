"""A pinned synthetic metadata fixture is not a study, artifact, or public disposition."""

import builtins
from dataclasses import FrozenInstanceError, asdict, dataclass
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pytest
import yaml

from stochastic_warfare.application_paths import catalog_resource_manifest
from stochastic_warfare.build_identity import write_build_identity
from stochastic_warfare.validation.historical_backtest.claims import (
    ClaimSourceKind,
    HistoricalClaimLedgerLoader,
    scan_historical_claim_sources,
)
from tests.unit.validation.test_historical_integrity import _review_candidate


APP, WHEEL = "application-tree", "python-distribution"
REVISION = "c1" * 20
CLAIM_ID = "fixture.c1"
SCENARIO = "data/scenarios/fixture-s1/scenario.yaml"
LEDGER = "data/validation/historical_claims.yaml"
METRICS = ["fixture_m2", "fixture_m1"]  # order is declared, not alphabetical
# External pins for this exact known synthetic vector, never installed as
# production trust or obtained from candidate files during verification.
REFERENCE_PINS = {
    APP: "7530965d9959366c84ee5d62e3ec3ee84734de81cdf4e16851297e480fc4882c",
    WHEEL: "7ed333b73ed66fd54d774f043677b9def5de40575be91a698e98236be80ed3bc",
}


def _digest(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def _json(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _files(root: Path) -> dict[Path, bytes]:
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@dataclass(frozen=True)
class _Package:
    root: Path
    layout: str

    @property
    def data_owner(self) -> Path:
        return self.root if self.layout == APP else self.root / "stochastic_warfare/resources"

    @property
    def receipt(self) -> Path:
        return self.root / "stochastic_warfare/_claim_provenance.json"

    @property
    def identity(self) -> Path:
        return self.root / "stochastic_warfare/_build_identity.json"

    def manifest(self) -> dict[str, Any]:
        data = self.data_owner / "data"
        # This fixture has YAML only at leaf directories, so lexicographic
        # paths are also the catalog walk's sorted depth-first order.
        entries = []
        for path in sorted(data.rglob("*.yaml")):
            payload = path.read_bytes()
            entries.append(f"{path.relative_to(data).as_posix()}\0{len(payload)}\0{_digest(payload)}\n".encode())
        return {"catalog_sha256": _digest(b"".join(entries)), "catalog_file_count": len(entries)}

    def seal(self) -> str:
        # Sealing is a *builder* operation, never part of candidate verification.
        identity = write_build_identity(self.root, REVISION, artifact_layout=self.layout)
        return _digest(identity.read_bytes())


def _build(
    root: Path,
    layout: str,
    *,
    nonempty: bool = True,
    scenario: dict[str, list[dict[str, str]]] | None = None,
    bound_collection: str = "documented_outcomes",
) -> tuple[_Package, str]:
    package = _Package(root, layout)
    for name in ("stochastic_warfare/__init__.py", "api/__init__.py"):
        _write(root / name, b"# synthetic fixture\n")
    if layout == APP:
        for name in ("pyproject.toml", "uv.lock"):
            _write(root / name, b"# synthetic fixture\n")

    # These identifiers do not name real artifacts or plans. No evidence
    # file, plan file, Git repository, or simulated result is constructed.
    artifact = {
        "study_id": "fixture.s1",
        "artifact_path": "docs/evidence/fixture-a1.json",
        "artifact_sha256": _digest(b"fixture-a1"),
        "plan_sha256": _digest(b"fixture-p1"),
        "execution_commit": "a1" * 20,
        "execution_ledger_path": LEDGER,
        "execution_ledger_sha256": _digest(b"fixture-l1"),
        "predeclaration_revision": "b1" * 20,
        "predeclaration_plan_path": "data/validation/historical_studies/fixture-p1.yaml",
        "predeclaration_contract_sha256": _digest(b"fixture-k1"),
        "intended_use": "Synthetic fixture only.",
        "event_scope": "Synthetic metadata only.",
    }
    if scenario is None:
        scenario = {"documented_outcomes": [{"name": name} for name in METRICS]}
    _write(package.data_owner / SCENARIO, yaml.safe_dump(scenario).encode())
    locator = {"kind": "yaml_path", "segments": [bound_collection]}
    row = {
        "claim_id": CLAIM_ID,
        "scenario_path": SCENARIO,
        "content_sha256": _digest(_json({**locator, "content": scenario[bound_collection]})),
        "metric_ids": METRICS,
        "artifact": artifact,
    }
    claim = {
        "claim_id": CLAIM_ID,
        "repository_path": SCENARIO,
        "scenario_path": SCENARIO,
        "surface": "scenario_documented_outcomes",
        "locator": locator,
        "content_sha256": row["content_sha256"],
        "metric_scope": METRICS,
        "reason_codes": ["fixture_only"],
        "limitation": "Synthetic fixture, not historical evidence.",
        "current_engine_regression_evidence": False,
        "disposition": "production_validated" if nonempty else "unsupported",
        "accepted_evidence": {
            **{key: artifact[key] for key in ("study_id", "artifact_path", "artifact_sha256")},
            "metric_bindings": [{"claim_metric": name, "study_metric_id": name} for name in METRICS],
        }
        if nonempty
        else None,
    }
    (candidate,) = scan_historical_claim_sources(
        package.data_owner, source_kinds=frozenset({ClaimSourceKind.SCENARIO_YAML})
    )
    ledger = {
        "schema_version": 2,
        "ledger_id": "fixture.l1",
        "claim_source_scanner_version": 3,
        "claim_source_reviews": [_review_candidate(candidate, claim_ids=[CLAIM_ID])],
        "claims": [claim],
    }
    full = _digest(_json(ledger))
    projected = _digest(_json({**ledger, "ledger_id": "historical_claim_dispositions.packaged.v2"}))
    ledger_bytes = yaml.safe_dump({**ledger, "ledger_sha256": full}).encode()
    _write(package.data_owner / LEDGER, ledger_bytes)
    _write(package.data_owner / "data/validation/fixture.yaml", b"fixture: 1\n")
    _write(
        package.receipt,
        _json(
            {
                "schema_version": 1,
                "purpose": "synthetic-fixture-only",
                "revision": REVISION,
                "artifact_layout": layout,
                **package.manifest(),
                "ledger_bytes_sha256": _digest(ledger_bytes),
                "ledger_sha256": full,
                "projected_ledger_sha256": projected,
                "claims": [row] if nonempty else [],
            }
        ),
    )
    return package, package.seal()


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("STOCHASTIC_WARFARE_DATA_ROOT", str(tmp_path / "unused"))

    def forbidden(*args, **kwargs):
        pytest.fail("synthetic fixture verification must not launch Git or other subprocesses")

    monkeypatch.setattr(subprocess, "Popen", forbidden)


def _verify(package: _Package, pin: str):
    from stochastic_warfare.validation.historical_backtest.no_git_receipt import (
        FixtureTrustAnchor,
        verify_fixture_receipt,
    )

    return verify_fixture_receipt(package.root, test_anchor=FixtureTrustAnchor(build_identity_sha256=pin))


@pytest.mark.parametrize("layout", [APP, WHEEL])
@pytest.mark.parametrize("nonempty", [False, True], ids=["zero-references", "one-reference"])
@pytest.mark.test_evidence("behavioral_oracle")
def test_pinned_result_is_metadata_only(tmp_path: Path, layout: str, nonempty: bool) -> None:
    package, pin = _build(tmp_path / "candidate", layout, nonempty=nonempty)
    before = _files(package.root)
    expected = {
        "revision": REVISION,
        "artifact_layout": layout,
        "source_manifest_sha256": json.loads(package.identity.read_bytes())["source_manifest_sha256"],
        "catalog_sha256": package.manifest()["catalog_sha256"],
        "claim_ids": (CLAIM_ID,) if nonempty else (),
    }
    if nonempty:
        assert pin == REFERENCE_PINS[layout]
    result = _verify(package, REFERENCE_PINS[layout] if nonempty else pin)
    assert asdict(result) == expected
    assert _files(package.root) == before
    with pytest.raises(FrozenInstanceError):
        result.claim_ids = ()
    # The unmodified public loader must still require real repository evidence,
    # even after a positive fixture result for precisely this root.
    loader = HistoricalClaimLedgerLoader(package.data_owner)
    load = loader.load_scenario_catalog if layout == APP else loader.load_packaged_scenario_catalog
    if nonempty:
        with pytest.raises(ValueError, match="accepted artifact.*unavailable or invalid"):
            load(LEDGER)
    else:
        summary = load(LEDGER).scenario_summary(package.data_owner / SCENARIO)
        assert summary.accepted_claim_ids == ()
        assert summary.aggregate_disposition.value == "unsupported"


def test_pin_is_explicit_and_keyword_only(tmp_path: Path) -> None:
    from stochastic_warfare.validation.historical_backtest.no_git_receipt import (
        FixtureTrustAnchor,
        verify_fixture_receipt,
    )

    package, pin = _build(tmp_path / "candidate", APP)
    anchor = FixtureTrustAnchor(build_identity_sha256=pin)
    with pytest.raises(TypeError):
        verify_fixture_receipt(package.root)
    with pytest.raises(TypeError):
        verify_fixture_receipt(package.root, anchor)
    with pytest.raises(ValueError):
        verify_fixture_receipt(package.root, test_anchor=None)
    with pytest.raises(ValueError):
        _verify(package, _digest(b"unrelated fixture pin"))


@pytest.mark.parametrize(("layout", "replace_subjects"), [(APP, False), (WHEEL, True)])
@pytest.mark.test_evidence("behavioral_oracle")
def test_substituted_package_still_needs_its_own_pin(tmp_path: Path, layout: str, replace_subjects: bool) -> None:
    package, original_pin = _build(tmp_path / "candidate", layout)
    # A well-formed plan digest is pin-bound metadata, not a checked-in plan.
    # Keep every inner join valid and replace even the outer build identity.
    receipt = json.loads(package.receipt.read_bytes())
    receipt["claims"][0]["artifact"]["plan_sha256"] = _digest(b"fixture-p2")
    if replace_subjects:
        (package.root / "api/__init__.py").write_bytes(b"# second synthetic fixture\n")
        ledger = package.data_owner / LEDGER
        ledger.write_bytes(b"# second synthetic fixture\n" + ledger.read_bytes())
        receipt["ledger_bytes_sha256"] = _digest(ledger.read_bytes())
        receipt.update(package.manifest())
    package.receipt.write_bytes(_json(receipt))
    other_pin = package.seal()
    assert other_pin != original_pin
    assert _verify(package, other_pin).claim_ids == (CLAIM_ID,)
    with pytest.raises(ValueError):
        _verify(package, original_pin)


@pytest.mark.parametrize("subject", ["source", "receipt", "identity-bytes"])
@pytest.mark.test_evidence("behavioral_oracle")
def test_outer_seal_covers_exact_bytes(tmp_path: Path, subject: str) -> None:
    package, pin = _build(tmp_path / "candidate", APP)
    path = {"source": package.root / "api/__init__.py", "receipt": package.receipt, "identity-bytes": package.identity}[
        subject
    ]
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError):
        _verify(package, pin)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("purpose", "fixture-other"),
        ("schema_version", True),
        ("revision", "d1" * 20),
        ("artifact_layout", APP),
        ("catalog_file_count", 4),
        ("catalog_file_count", 3.0),  # numerically equal to the real count, wrong JSON type
        ("catalog_sha256", _digest(b"fixture-other-catalog")),
        ("ledger_sha256", _digest(b"fixture-other-full")),
        ("projected_ledger_sha256", _digest(b"fixture-other-projection")),
        ("unexpected_field", "fixture-extra"),
    ],
)
@pytest.mark.test_evidence("behavioral_oracle")
def test_inner_receipt_requires_exact_header(tmp_path: Path, field: str, replacement: Any) -> None:
    package, _ = _build(tmp_path / "candidate", WHEEL)
    receipt = json.loads(package.receipt.read_bytes())
    receipt[field] = replacement
    package.receipt.write_bytes(_json(receipt))
    pin = package.seal()  # pin the changed receipt, not its predecessor
    with pytest.raises(ValueError):
        _verify(package, pin)


@pytest.mark.parametrize(
    "ids", [(), (CLAIM_ID, "fixture.c2"), (CLAIM_ID, CLAIM_ID)], ids=["missing", "extra", "duplicate"]
)
@pytest.mark.test_evidence("behavioral_oracle")
def test_inner_claims_are_an_exact_inventory(tmp_path: Path, ids: tuple[str, ...]) -> None:
    package, _ = _build(tmp_path / "candidate", APP)
    receipt = json.loads(package.receipt.read_bytes())
    (row,) = receipt["claims"]
    receipt["claims"] = [dict(row, claim_id=claim_id) for claim_id in ids]
    package.receipt.write_bytes(_json(receipt))
    pin = package.seal()
    with pytest.raises(ValueError):
        _verify(package, pin)


@pytest.mark.parametrize(
    ("scope", "key", "value"),
    [
        ("claim", "content_sha256", _digest(b"fixture-other-content")),
        ("claim", "scenario_path", SCENARIO.replace("s1", "s2")),
        ("claim", "metric_ids", list(reversed(METRICS))),
        ("claim", "fixture_extra", True),
        ("artifact", "study_id", "fixture.s2"),
        ("artifact", "artifact_sha256", _digest(b"fixture-a2")),
        ("artifact", "plan_sha256", "not-a-digest"),
        ("artifact", "predeclaration_revision", None),  # missing required field
    ],
)
@pytest.mark.test_evidence("behavioral_oracle")
def test_inner_claim_facts_bind_the_ledger(tmp_path: Path, scope: str, key: str, value: Any) -> None:
    package, _ = _build(tmp_path / "candidate", APP)
    receipt = json.loads(package.receipt.read_bytes())
    (row,) = receipt["claims"]
    target = row if scope == "claim" else row["artifact"]
    if value is None:
        del target[key]
    else:
        target[key] = value
    package.receipt.write_bytes(_json(receipt))
    pin = package.seal()
    with pytest.raises(ValueError):
        _verify(package, pin)


@pytest.mark.parametrize("layout", [APP, WHEEL])
@pytest.mark.parametrize("mutation", ["ledger-bytes", "catalog-bytes", "stale-scenario-review"])
@pytest.mark.test_evidence("behavioral_oracle")
def test_inner_verification_reads_the_layout_owned_catalog(tmp_path: Path, layout: str, mutation: str) -> None:
    package, _ = _build(tmp_path / "candidate", layout)
    receipt = json.loads(package.receipt.read_bytes())
    if mutation == "ledger-bytes":
        ledger = package.data_owner / LEDGER
        ledger.write_bytes(b"\r\n" + ledger.read_bytes())  # inert YAML
        receipt.update(package.manifest())  # only raw ledger digest is now stale
    elif mutation == "catalog-bytes":
        (package.data_owner / "data/validation/fixture.yaml").write_bytes(b"fixture: 2\n")
    else:
        # Same scenario, outcomes, metrics, and content digest. Only the
        # scanner's source review is now stale; the catalog and pin are fresh.
        scenario = package.data_owner / SCENARIO
        scenario.write_bytes(scenario.read_bytes() + b"# No historical outcome is validated by this fixture.\n")
        receipt.update(package.manifest())
    package.receipt.write_bytes(_json(receipt))
    pin = package.seal()
    with pytest.raises(ValueError):
        _verify(package, pin)


def test_resealed_reference_must_select_documented_outcomes(tmp_path: Path) -> None:
    scenario = {
        "documented_outcomes": [{"name": name, "value": "declared"} for name in METRICS],
        "fixture_notes": [{"name": name, "value": "unrelated"} for name in METRICS],
    }
    # Same scenario bytes and scanner review in both fixtures. Only the
    # selected list changes; the builder seals its digest into ledger and row.
    correct, correct_pin = _build(tmp_path / "correct", APP, scenario=scenario)
    wrong, wrong_pin = _build(tmp_path / "wrong", APP, scenario=scenario, bound_collection="fixture_notes")
    assert _verify(correct, correct_pin).claim_ids == (CLAIM_ID,)
    assert wrong_pin != correct_pin
    with pytest.raises(ValueError, match="locator|documented_outcomes"):
        _verify(wrong, wrong_pin)


def test_application_fixture_ignores_unowned_cache_scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package, pin = _build(tmp_path / "candidate", APP)
    assert pin == REFERENCE_PINS[APP]
    before = _verify(package, REFERENCE_PINS[APP])
    data = package.data_owner / "data"
    manifest = catalog_resource_manifest(data)

    # In an application tree (unlike a wheel) this cache isn't package
    # source either. Don't reseal: the existing external pin must still work.
    cached = data / "terrain_cache" / "tile" / "scenario.yaml"
    _write(cached, b"documented_outcomes: [")
    assert catalog_resource_manifest(data) == manifest

    def reject_cache_open(opener):
        def checked(*args, **kwargs):
            file = args[0] if args else kwargs.get("file", kwargs.get("path"))
            if isinstance(file, (str, bytes, os.PathLike)) and os.fsdecode(file) == str(cached):
                pytest.fail(f"fixture verification opened an excluded cache file: {file}")
            return opener(*args, **kwargs)

        return checked

    for module in (builtins, io, os):
        monkeypatch.setattr(module, "open", reject_cache_open(module.open))
    assert _verify(package, REFERENCE_PINS[APP]) == before


@pytest.mark.parametrize("subject", ["receipt", "identity", "catalog-yaml"])
@pytest.mark.parametrize("change", ["missing", "symlink"])
def test_subjects_must_be_present_regular_files(tmp_path: Path, subject: str, change: str) -> None:
    package, pin = _build(tmp_path / "candidate", APP)
    path = {"receipt": package.receipt, "identity": package.identity, "catalog-yaml": package.data_owner / LEDGER}[
        subject
    ]
    target = tmp_path / "same-bytes"
    path.rename(target)
    if change == "symlink":
        path.symlink_to(target)
    elif subject == "receipt":
        pin = package.seal()  # missing receipt, but not a stale source manifest
    with pytest.raises((OSError, ValueError)):
        _verify(package, pin)


def test_no_checkout_fallback_above_candidate(tmp_path: Path) -> None:
    package, pin = _build(tmp_path / "candidate", APP)
    # A worktree marker need not be a directory. Never initialize or invoke Git.
    (tmp_path / ".git").write_bytes(b"gitdir: missing-fixture-metadata\n")
    with pytest.raises(ValueError):
        _verify(package, pin)


def test_unreadable_package_source_is_not_treated_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package, pin = _build(tmp_path / "candidate", APP)
    # Empty directories do not change the source manifest; inability to check
    # whether they are still empty must not count as a complete capture.
    directory = package.root / "api" / "optional"
    directory.mkdir()
    scan = os.scandir

    def deny(path="."):
        if path == directory or path == str(directory):
            raise PermissionError("fixture source cannot be enumerated")
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny)
    with pytest.raises((OSError, ValueError), match="enumerat"):
        _verify(package, pin)


@pytest.mark.test_evidence("behavioral_oracle")
def test_resealed_invalid_scenario_reports_a_fixture_error(tmp_path: Path) -> None:
    package, _ = _build(tmp_path / "candidate", APP)
    _write(package.data_owner / SCENARIO, b"documented_outcomes: [")
    receipt = json.loads(package.receipt.read_bytes())
    receipt.update(package.manifest())
    package.receipt.write_bytes(_json(receipt))
    with pytest.raises(ValueError, match="YAML"):
        _verify(package, package.seal())


@pytest.mark.parametrize(("subject", "key"), [("receipt", b'"plan_sha256":'), ("identity", b'"commit":')])
@pytest.mark.parametrize("suffix", ["duplicate-key", "trailing-json"])
@pytest.mark.test_evidence("behavioral_oracle")
def test_pinned_subject_requires_unambiguous_json(tmp_path: Path, subject: str, key: bytes, suffix: str) -> None:
    package, _ = _build(tmp_path / "candidate", WHEEL)
    path = package.receipt if subject == "receipt" else package.identity
    raw = path.read_bytes()
    if suffix == "duplicate-key":
        assert raw.count(key) == 1
        raw = raw.replace(key, key + b'"invalid",' + key)  # last-wins parsers see the valid value
    else:
        raw += b"\n{}"
    path.write_bytes(raw)
    # When the identity itself is malformed, bind precisely those bytes.
    pin = package.seal() if subject == "receipt" else _digest(raw)
    with pytest.raises(ValueError):
        _verify(package, pin)
