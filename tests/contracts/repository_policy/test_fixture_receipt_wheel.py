"""Exercise the synthetic receipt verifier on a real installation, not the build tree."""

from __future__ import annotations

from importlib.metadata import Distribution
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import unquote
from zipfile import ZipFile

import pytest

from tests.unit.validation.test_no_git_receipt import CLAIM_ID, LEDGER, REFERENCE_PINS, SCENARIO, WHEEL, _build


VERIFIER = Path(__file__).resolve().parents[3] / "scripts/verify_no_git_receipt.py"
DIST = "sw-receipt-regression-fixture"
DIST_INFO = DIST.replace("-", "_") + "-0.0.0.dist-info"
RECEIPT = "stochastic_warfare/_claim_provenance.json"
FIXTURE_FILES = {
    "api/__init__.py",
    "stochastic_warfare/__init__.py",
    "stochastic_warfare/_build_identity.json",
    RECEIPT,
    f"stochastic_warfare/resources/{SCENARIO}",
    f"stochastic_warfare/resources/{LEDGER}",
    "stochastic_warfare/resources/data/validation/fixture.yaml",
}


def _run(step: str, *args: str | Path, cwd: Path, rejection: str | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
    env.update(
        UV_CACHE_DIR=str(cwd / "private-uv-cache"), UV_OFFLINE="1", UV_NO_CONFIG="1", UV_PYTHON_DOWNLOADS="never"
    )
    for key in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    if VERIFIER in args:
        env["PATH"] = ""  # The trusted verifier doesn't need Git or any other command.
    proc = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=90)
    if rejection is not None:
        assert proc.returncode == 1 and f"fixture receipt rejected: {rejection}" in proc.stderr, (step, proc)
    else:
        assert proc.returncode == 0, (step, proc.stdout, proc.stderr)
    return proc.stdout


@pytest.mark.test_evidence("behavioral_oracle")
def test_installed_fixture_wheel_requires_the_original_receipt(tmp_path: Path) -> None:
    pin = REFERENCE_PINS[WHEEL]  # Caller-held before building; discard the builder's digest.
    tmp_path = tmp_path.resolve()
    external_pin = tmp_path / "expected-build-identity.sha256"
    external_pin.write_text(pin + "\n", encoding="ascii")
    stage = tmp_path / "stage"
    _build(stage, WHEEL)
    uv = shutil.which("uv")
    assert uv is not None, "offline fixture wheel test requires uv"
    # uv ships its matching build backend. A clean runner must not need a
    # pre-warmed setuptools cache or any network dependency to build the fixture.
    backend_version = _run("identify bundled backend", uv, "--version", cwd=tmp_path).split()[1]
    (stage / "pyproject.toml").write_text(
        f"""\
[build-system]
requires = ["uv_build=={backend_version}"]
build-backend = "uv_build"
[project]
name = "{DIST}"
version = "0.0.0"
requires-python = ">=3.12"
[tool.uv.build-backend]
module-name = ["api", "stochastic_warfare"]
module-root = ""
""",
        encoding="utf-8",
    )
    out = tmp_path / "dist"
    _run(
        "build wheel",
        uv,
        "build",
        "--no-index",
        "--python",
        sys.executable,
        "--wheel",
        "--out-dir",
        out,
        stage,
        cwd=tmp_path,
    )
    (wheel,) = out.glob("*.whl")
    wheel_bytes = wheel.read_bytes()
    with ZipFile(wheel) as archive:
        members = [member.filename for member in archive.infolist() if not member.is_dir()]
        metadata = {f"{DIST_INFO}/{f}" for f in ("METADATA", "RECORD", "WHEEL")}
        assert sorted(members) == sorted(FIXTURE_FILES | metadata)
        assert all(pin.encode("ascii") not in archive.read(name) for name in members)
        for name in FIXTURE_FILES:
            assert archive.read(name) == (stage / name).read_bytes()
    shutil.rmtree(stage)  # The installed verifier target cannot fall back to staging.

    venv = tmp_path / "venv"
    _run("create isolated venv", uv, "venv", "--python", sys.executable, venv, cwd=tmp_path)
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    query = "import sysconfig; print(sysconfig.get_path('purelib'))"
    site = Path(_run("locate site-packages", python, "-IB", "-c", query, cwd=tmp_path).strip())
    assert site.is_absolute() and site.resolve() == site and site.is_relative_to(venv)
    assert not any(os.path.lexists(parent / ".git") for parent in (site, *site.parents))
    assert not (site / DIST_INFO).exists()
    install = (
        uv,
        "pip",
        "install",
        "--no-index",
        "--no-deps",
        "--link-mode",
        "copy",
        "--python",
        python,
    )
    _run("install fixture wheel", *install, wheel, cwd=tmp_path)
    dist = Distribution.at(site / DIST_INFO)
    assert dist.metadata["Name"] == DIST and dist.version == "0.0.0"
    origin = json.loads((site / DIST_INFO / "direct_url.json").read_bytes())
    assert unquote(origin["url"]) == unquote(wheel.as_uri())
    assert "archive_info" in origin and "dir_info" not in origin
    assert FIXTURE_FILES <= {path.as_posix() for path in dist.files or ()}
    with ZipFile(wheel) as archive:
        for name in FIXTURE_FILES:
            installed = site / name
            assert installed.resolve() == installed and installed.is_file() and installed.stat().st_nlink == 1
            assert installed.read_bytes() == archive.read(name)

    verify = (
        sys.executable,
        "-IB",
        VERIFIER,
        "--package-root",
        site,
        "--test-identity-sha256",
        external_pin.read_text(encoding="ascii").strip(),
    )
    positive = json.loads(_run("verify installed receipt", *verify, cwd=tmp_path))
    assert positive["fixture_claim_ids"] == [CLAIM_ID]
    assert positive["artifact_layout"] == WHEEL and positive["check"] == "synthetic-fixture-only"
    assert positive["release_accepted"] is False

    with (site / RECEIPT).open("ab") as receipt:
        receipt.write(b"\n")  # Valid JSON, different sealed bytes. Mutate only the disposable copy.
    assert (
        _run(
            "reject altered installed receipt",
            *verify,
            cwd=tmp_path,
            rejection="fixture source manifest differs from the pinned digest",
        )
        == ""
    )
    assert wheel.read_bytes() == wheel_bytes
    assert external_pin.read_text(encoding="ascii") == pin + "\n"

    _run("reinstall original wheel", *install, "--reinstall", wheel, cwd=tmp_path)
    assert json.loads(_run("verify restored installation", *verify, cwd=tmp_path)) == positive
