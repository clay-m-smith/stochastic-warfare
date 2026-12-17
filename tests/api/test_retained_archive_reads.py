"""Public GET contract for retained administrative events in completed runs."""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from api.database import Database

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


def _note(tick: int, label: str) -> dict[str, object]:
    return {
        "tick": tick,
        "event_type": "CatalogNote",
        "source": "filing-desk",
        "timestamp": None,
        "data": {"label": label},
    }


async def _store(db: Database, run_id: str, archive: str) -> str:
    await db.create_run(run_id, "archive", "synthetic", seed=1, max_ticks=20)
    await db.update_run_status(run_id, "completed", events_json=archive)
    return f"/api/runs/{run_id}/events"


async def test_filtered_page_preserves_archive_order_and_duplicates(app, client):
    upper = _note(8, "amendment")
    copy = _note(5, "receipt")
    other = _note(5, "index")
    rows = [
        _note(5, "header"), _note(4, "too early"), {**upper, "event_type": "FileOpened"},
        upper, copy, other, copy, _note(9, "too late"), _note(6, "footer"),
    ]
    url = await _store(app.state.db, "filings", json.dumps(rows))

    response = await client.get(url, params={
        "event_type": "CatalogNote", "tick_min": 5, "tick_max": 8, "offset": 1, "limit": 4,
    })
    assert response.status_code == 200
    assert response.json() == {
        "events": [upper, copy, other, copy], "total": 6, "offset": 1, "limit": 4,
    }


async def test_whole_archive_must_parse_but_only_requested_items_must_validate(app):
    first = _note(1, "header")
    bad_json = await _store(app.state.db, "bad-json", f"[{json.dumps(first)}, not-json]")
    bad_time = await _store(app.state.db, "bad-time", json.dumps([
        first, {**_note(2, "footer"), "timestamp": "not a date"},
    ]))

    # Observe the public error status rather than raising the server exception in-process.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(bad_json, params={"limit": 1})
        assert response.status_code == 500

        response = await client.get(bad_time, params={"limit": 1})
        assert response.status_code == 200
        assert response.json() == {"events": [first], "total": 2, "offset": 0, "limit": 1}

        response = await client.get(bad_time, params={"offset": 1, "limit": 1})
        assert response.status_code == 500


async def test_valid_event_archive_succeeds_when_unrelated_result_json_is_malformed(app, client):
    first = _note(1, "header")
    db: Database = app.state.db
    await db.create_run("corrupt-result", "archive", "synthetic", seed=1, max_ticks=20)
    await db.update_run_status(
        "corrupt-result",
        "completed",
        result_json="{not-valid-json",
        events_json=json.dumps([first]),
    )
    response = await client.get("/api/runs/corrupt-result/events", params={"limit": 10})
    assert response.status_code == 200
    assert response.json() == {"events": [first], "total": 1, "offset": 0, "limit": 10}


async def test_valid_event_archive_succeeds_when_unrelated_result_json_has_invalid_utf8(app, client):
    first = _note(1, "header")
    db: Database = app.state.db
    await db.create_run("invalid-utf8-result", "archive", "synthetic", seed=1, max_ticks=20)
    await db.update_run_status(
        "invalid-utf8-result",
        "completed",
        events_json=json.dumps([first]),
    )
    # Write raw non-UTF-8 bytes as TEXT into the unrelated result_json column;
    # a SELECT * row fetch fails UTF-8 decoding in sqlite3, whereas querying
    # events_json directly stays isolated from unrelated columns.
    assert db._conn is not None
    await db._conn.execute(
        "UPDATE runs SET result_json = CAST(X'fffe' AS TEXT) WHERE id = ?",
        ("invalid-utf8-result",),
    )
    await db._conn.commit()
    response = await client.get("/api/runs/invalid-utf8-result/events", params={"limit": 10})
    assert response.status_code == 200
    assert response.json() == {"events": [first], "total": 1, "offset": 0, "limit": 10}


async def test_stored_legacy_max_ticks_win_batch_returns_409_without_rewriting_db(app, client):
    from pathlib import Path
    from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
    from stochastic_warfare.tools._run_helpers import AnalysisRunner

    data_dir = Path(app.state.settings.data_dir)
    prepared = SimulationRuntimeFactory().prepare(
        data_dir / "scenarios/test_campaign/scenario.yaml",
        data_dir,
        (AnalysisVariant(variant_id="batch"),),
    )
    side = prepared.side_ids[0]
    metric = f"win_{side}"
    batch = AnalysisRunner(prepared, ("ticks_executed", metric)).run_variant(
        "batch", num_iterations=1, base_seed=0, max_ticks=1,
    )
    envelope = {
        "ordered_metrics": list(batch.ordered_metrics),
        "raw_metrics": {k: list(v) for k, v in batch.metrics_dict().items()},
        "statistics": batch.statistics_dict(),
        "provenance": batch.provenance_dict(),
    }
    envelope["provenance"]["runs"][0]["winning_side"] = side
    envelope["raw_metrics"][metric] = [1.0]
    envelope["statistics"][metric] = {
        "mean": 1.0,
        "median": 1.0,
        "std": 0.0,
        "min": 1.0,
        "max": 1.0,
        "p5": 1.0,
        "p95": 1.0,
        "n": 1,
    }
    raw_stored = json.dumps(envelope)
    db: Database = app.state.db
    await db.create_batch(
        "legacy-max-ticks-batch",
        "test_campaign",
        str(data_dir / "scenarios/test_campaign/scenario.yaml"),
        num_iterations=1,
        base_seed=0,
        max_ticks=1,
    )
    await db.update_batch(
        "legacy-max-ticks-batch",
        status="completed",
        completed_iterations=1,
        metrics_json=raw_stored,
    )

    response = await client.get("/api/runs/batch/legacy-max-ticks-batch")
    assert response.status_code == 409
    assert "unsupported legacy max_ticks provisional-leader win encoding" in response.json()["detail"]
    row = await db.get_batch("legacy-max-ticks-batch")
    assert row is not None and row["metrics_json"] == raw_stored
