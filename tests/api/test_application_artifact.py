"""API-extra proof against an installed no-Git wheel."""

from __future__ import annotations

from importlib.metadata import distributions
import json
import os
from pathlib import Path
import shutil
import sys
from textwrap import dedent

from tests.artifact_support import (
    REPOSITORY_ROOT,
    BuiltArtifacts,
    run_command,
)
from stochastic_warfare.validation.historical_backtest import HistoricalClaimLedgerLoader

pytest_plugins = ("tests.artifact_support",)


def test_installed_api_extra_uses_packaged_resources(
    built_artifacts: BuiltArtifacts,
    tmp_path: Path,
) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    site = tmp_path / "api-site"
    environment = dict(os.environ)
    environment["UV_OFFLINE"] = "1"
    run_command(
        [
            uv,
            "pip",
            "install",
            "--python",
            sys.executable,
            "--offline",
            "--no-deps",
            "--target",
            os.fspath(site),
            os.fspath(built_artifacts.wheel),
        ],
        cwd=tmp_path,
        environment=environment,
    )
    product, = distributions(name="stochastic-warfare", path=[os.fspath(site)])
    assert "pydantic>=2.12.5" in (product.requires or [])
    environment.update(
        {
            "PYTHONPATH": os.fspath(site),
            "XDG_STATE_HOME": os.fspath(tmp_path / "api-state"),
        },
    )
    result = run_command(
        [
            sys.executable,
            "-c",
            dedent("""
                import asyncio
                import json
                from pathlib import Path

                from httpx import ASGITransport, AsyncClient
                from api import main
                from api.config import ApiSettings
                from stochastic_warfare import application_paths

                async def probe():
                    app = main.create_app(ApiSettings(db_path=":memory:"))
                    paths = app.state.application_paths
                    async with app.router.lifespan_context(app):
                        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                            listing = await client.get("/api/scenarios")
                            detail = await client.get("/api/scenarios/73_easting")
                            reveille = await client.get("/api/scenarios/reveille_engagement_1991")
                            health = await client.get("/api/health")
                    status = detail.json()["historical_validation"]
                    reveille_status = reveille.json()["historical_validation"]
                    print(json.dumps({
                        "mode": paths.mode.value,
                        "api": str(Path(main.__file__).resolve()),
                        "core": str(Path(application_paths.__file__).resolve()),
                        "catalog": str(paths.catalog_root.resolve()),
                        "list": listing.status_code,
                        "detail": detail.status_code,
                        "reveille_detail": reveille.status_code,
                        "health": health.status_code,
                        "count": len(listing.json()),
                        "aggregate_disposition": status["aggregate_disposition"],
                        "current_engine_regression_evidence": status["current_engine_regression_evidence"],
                        "accepted_claim_ids": status["accepted_claim_ids"],
                        "reveille_disposition": reveille_status["aggregate_disposition"],
                        "reveille_accepted_claim_ids": reveille_status["accepted_claim_ids"],
                    }))

                asyncio.run(probe())
            """),
        ],
        cwd=tmp_path,
        environment=environment,
    )
    # Retain only this projection (not the full scenario) in captured test output.
    print(result.stdout.strip())
    observed = json.loads(result.stdout)
    checkout_ledger = HistoricalClaimLedgerLoader(REPOSITORY_ROOT).load(
        REPOSITORY_ROOT / "data/validation/historical_claims.yaml",
    )
    expected_reveille = checkout_ledger.scenario_summary(
        "data/scenarios/reveille_engagement_1991/scenario.yaml",
    )
    assert observed.pop("current_engine_regression_evidence") is True
    assert observed == {
        "mode": "package",
        "api": os.fspath(site / "api/main.py"),
        "core": os.fspath(site / "stochastic_warfare/application_paths.py"),
        "catalog": os.fspath(site / "stochastic_warfare/resources/data"),
        "list": 200,
        "detail": 200,
        "reveille_detail": 200,
        "health": 200,
        "count": 53,
        "aggregate_disposition": "unsupported",
        "accepted_claim_ids": [],
        "reveille_disposition": expected_reveille.aggregate_disposition.value,
        "reveille_accepted_claim_ids": list(expected_reveille.accepted_claim_ids),
    }
