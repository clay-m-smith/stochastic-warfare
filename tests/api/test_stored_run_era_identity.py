"""Completed run detail describes the launched era, not today's registry."""

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from api.config import ApiSettings
from api.main import create_app
from stochastic_warfare.core import era

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

_FILING = """\
name: Civilian filing
date: '2000-01-01T00:00:00Z'
era: Filing_Copy
duration_hours: 1
tick_duration_seconds: 1
terrain: {width_m: 100000, height_m: 2000, cell_size_m: 500, terrain_type: open_field}
deployment: {mode: manual}
sides:
  - side: civilian
    units: [{unit_type: civilian_noncombatant, count: 1, position: [1000, 1000]}]
  - side: neutral
    units: [{unit_type: civilian_noncombatant, count: 1, position: [99000, 1000]}]
victory_conditions: [{type: time_expired, params: {max_duration_s: 1}}]
"""


async def test_stored_era_survives_registry_replacement_and_db_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(era, "_ERA_REGISTRY", era._ERA_REGISTRY.copy())
    era.register_era_config("filing_copy", era.EraConfig(era=era.Era.WW1))
    source = tmp_path / "filing.yaml"
    source.write_bytes(_FILING.encode())
    settings = ApiSettings(
        db_path=str(tmp_path / "filing.db"), artifact_dir=str(tmp_path / "artifacts"),
        data_dir=str(Path(__file__).resolve().parents[2] / "data"),
    )
    writer = create_app(settings)
    async with writer.router.lifespan_context(writer):
        manager = writer.state.run_manager
        run_id = await manager.submit("filing", str(source), seed=40, max_ticks=2)
        # Submission has prepared the source. Even the summary writer must not
        # resolve the alias against this replacement.
        era.register_era_config("filing_copy", era.EraConfig(era=era.Era.MODERN))
        queue = manager.subscribe(run_id)
        if queue is not None:
            async with asyncio.timeout(60):
                while await queue.get() is not None:
                    pass
        row = await writer.state.db.get_run_detail(run_id)
        assert row is not None and row["status"] == "completed", row
        stored = json.loads(row["result_json"])
        # An archive with the pre-receipt layout, otherwise a genuine summary.
        legacy = {key: value for key, value in stored.items() if key != "effective_era"}
        legacy["provenance"] = {k: v for k, v in stored["provenance"].items() if k != "era_provenance"}
        await writer.state.db.create_run("legacy", "filing", str(source), 40, 2)
        await writer.state.db.update_run_status(
            "legacy", "completed", completed_at=row["completed_at"], result_json=json.dumps(legacy),
        )

    source.unlink()
    reader = create_app(settings)
    async with reader.router.lifespan_context(reader):
        async with AsyncClient(transport=ASGITransport(app=reader), base_url="http://test") as client:
            archived = await client.get("/api/runs/legacy")
            assert archived.status_code == 200
            assert archived.json()["result"] == legacy
            response = await client.get(f"/api/runs/{run_id}")
            assert response.status_code == 200
            detail = response.json()

    assert detail["status"] == "completed"
    result = detail["result"]
    assert result == stored
    assert result["ticks_executed"] == result["duration_s"] == 1
    assert result["victory"]["condition_type"] == "time_expired"
    assert result["provenance"]["execution_mode"] == "strict"
    assert result["source_fingerprint"] == hashlib.sha256(_FILING.encode()).hexdigest()
    assert result.get("effective_era") == {"selected_registry_id": "filing_copy", "resolved_era": "ww1"}
    assert result["provenance"]["era_provenance"] == {
        "authored_registry_id": "filing_copy", "selected_registry_id": "filing_copy", "resolved_era": "ww1",
    }
