"""No-Git packaged API historical-claim verification and data-root drift tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent
from typing import Any

import pytest

from stochastic_warfare.validation.historical_backtest.packaged_attestation import (
    ATTESTATION_RECEIPT_RELATIVE_PATH,
)
from tests.catalog_fixture_support import copy_public_catalog
from tests.unit.validation.test_packaged_evidence_attestation import (
    ARTIFACT_RELATIVE,
    CLAIM_ID,
    accepted_repo,
)

pytestmark = [pytest.mark.api]

__all__ = ["accepted_repo"]


def _run_api_probe(
    package_root: Path,
    *,
    cwd: Path,
    data_dir: str | None = None,
    write_bytecode: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root)
    if write_bytecode:
        env.pop("PYTHONDONTWRITEBYTECODE", None)
    else:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["XDG_STATE_HOME"] = str(cwd / "state")
    script = dedent(
        """
        import asyncio
        import json
        import sys
        from pathlib import Path

        from httpx import ASGITransport, AsyncClient
        from api import main
        from api.config import ApiSettings

        async def probe():
            data_dir_arg = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None
            kwargs = {"db_path": ":memory:"}
            if data_dir_arg is not None:
                kwargs["data_dir"] = data_dir_arg
            app = main.create_app(ApiSettings(**kwargs))
            async with app.router.lifespan_context(app):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    listing = await client.get("/api/scenarios")
                    detail = await client.get("/api/scenarios/agincourt")
            listed = next(item for item in listing.json() if item["name"] == "agincourt")
            print(json.dumps({
                "list_status": listing.status_code,
                "detail_status": detail.status_code,
                "listed_hv": listed["historical_validation"],
                "detail_hv": detail.json()["historical_validation"],
            }, sort_keys=True))

        asyncio.run(probe())
        """,
    )
    args = [sys.executable, *(("-B",) if not write_bytecode else ()), "-c", script, data_dir or ""]
    return subprocess.run(args, cwd=cwd, env=env, check=False, capture_output=True, text=True)


def test_packaged_api_exposes_identical_production_validated_claims_without_git(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
) -> None:
    staged = tmp_path / "api-packaged"
    shutil.copytree(accepted_repo["attested_app"], staged, copy_function=shutil.copy2)

    assert not (staged / ".git").exists()
    assert not (staged / "docs").exists()
    assert (staged / ATTESTATION_RECEIPT_RELATIVE_PATH).is_file()

    proc = _run_api_probe(staged, cwd=tmp_path, write_bytecode=True)
    assert proc.returncode == 0, proc.stderr
    observed = json.loads(proc.stdout)
    assert observed["list_status"] == 200
    assert observed["detail_status"] == 200
    assert observed["listed_hv"] == observed["detail_hv"]

    hv = observed["detail_hv"]
    checkout_summary = accepted_repo["checkout_summary"]
    assert hv["aggregate_disposition"] == checkout_summary.aggregate_disposition.value == "production_validated"
    assert hv["accepted_claim_ids"] == list(checkout_summary.accepted_claim_ids) == [CLAIM_ID]
    assert hv["ledger_sha256"] == checkout_summary.ledger_sha256


def test_packaged_api_rejects_data_root_identity_drift(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
) -> None:
    staged = tmp_path / "api-drift"
    shutil.copytree(accepted_repo["attested_app"], staged, copy_function=shutil.copy2)

    # 1. External byte-identical copy of data/ must NOT inherit production_validated claims.
    external_data = tmp_path / "external-data"
    copy_public_catalog(staged / "data", external_data)
    ext_proc = _run_api_probe(staged, cwd=tmp_path, data_dir=str(external_data))
    assert ext_proc.returncode == 0, ext_proc.stderr
    ext_hv = json.loads(ext_proc.stdout)["detail_hv"]
    assert ext_hv["aggregate_disposition"] == "unsupported"
    assert ext_hv["accepted_claim_ids"] == []

    # 2. Symlink pointing to canonical staged/data must fail closed at catalog discovery.
    symlink_data = tmp_path / "symlink-data"
    symlink_data.symlink_to(staged / "data", target_is_directory=True)
    sym_proc = _run_api_probe(staged, cwd=tmp_path, data_dir=str(symlink_data))
    assert sym_proc.returncode != 0
    assert "must not traverse a symlink" in sym_proc.stderr
    assert "production_validated" not in sym_proc.stdout

    # 3. Relative data_dir resolving outside canonical staged/data must NOT inherit production_validated.
    decoy_cwd = tmp_path / "decoy-cwd"
    copy_public_catalog(staged / "data", decoy_cwd / "data")
    rel_outside = os.path.relpath(decoy_cwd / "data", staged)
    rel_proc = _run_api_probe(staged, cwd=decoy_cwd, data_dir=rel_outside)
    assert rel_proc.returncode == 0, rel_proc.stderr
    rel_hv = json.loads(rel_proc.stdout)["detail_hv"]
    assert rel_hv["aggregate_disposition"] == "unsupported"
    assert rel_hv["accepted_claim_ids"] == []


@pytest.mark.test_evidence("behavioral_oracle")
def test_packaged_api_fails_closed_when_packaged_evidence_tampered(
    accepted_repo: dict[str, Any],
    tmp_path: Path,
) -> None:
    staged = tmp_path / "api-tampered"
    shutil.copytree(accepted_repo["attested_app"], staged, copy_function=shutil.copy2)

    artifact = staged / ARTIFACT_RELATIVE
    artifact.write_bytes(artifact.read_bytes() + b" ")

    proc = _run_api_probe(staged, cwd=tmp_path)
    assert proc.returncode != 0
    assert "production_validated" not in proc.stdout
