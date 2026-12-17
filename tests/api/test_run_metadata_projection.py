"""The metadata routes must not transfer unrelated archive cells to Python."""

from __future__ import annotations

import json

import pytest

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.mark.parametrize("detail", [False, True], ids=["list", "detail"])
async def test_public_run_metadata_read(app, client, detail):
    db = app.state.db
    archive = '["archive only"]'
    config = {"note": "config only"}
    result = {"note": "result only"}
    await db.create_run("r", "café", "/filing", 7, 99, config)
    await db.update_run_status(
        "r", "failed", started_at="one", completed_at="two", result_json=json.dumps(result),
        error_message="arrêt", events_json=archive, snapshots_json=archive,
        frames_json=archive, terrain_json=archive,
    )
    full = await db.get_run("r")
    assert full == (await db.list_runs())[0]
    assert all(full[key] == archive for key in (
        "events_json", "snapshots_json", "frames_json", "terrain_json",
    ))
    summary = {
        "run_id": "r", "scenario_name": "café", "seed": 7, "status": "failed",
        "created_at": full["created_at"], "completed_at": "two", "error_message": "arrêt",
    }
    expected = {
        **summary, "scenario_path": "/filing", "started_at": "one", "max_ticks": 99,
        "config_overrides": config, "result": result,
    } if detail else [summary]

    # Observe actual SQLite output cells, not the spelling of the query.
    cells = []
    original = db.conn.row_factory

    def observe(cursor, values):
        cells.extend(values)
        return original(cursor, values)

    db.conn.row_factory = observe
    try:
        response = await client.get("/api/runs/r" if detail else "/api/runs")
    finally:
        db.conn.row_factory = original
    assert response.status_code == 200
    assert response.json() == expected
    assert "café" in cells
    assert archive not in cells
    if not detail:
        assert full["result_json"] not in cells
        assert full["config_overrides"] not in cells


async def test_public_run_list_filtered_tied_page(app, client):
    db = app.state.db
    scenario = "reader's copy"
    for run_id, name, status, stamp in (
        ("older", scenario, "pending", "1"),
        ("newest", scenario, "pending", "3"),
        ("wrong-name", "other", "pending", "3"),
        ("tie-z", scenario, "pending", "2"),
        ("wrong-status", scenario, "running", "3"),
        ("tie-a", scenario, "pending", "2"),
    ):
        await db.create_run(run_id, name, "/", 0, 1)
        await db.conn.execute(
            "UPDATE runs SET status=?, created_at=? WHERE id=?", (status, stamp, run_id),
        )
    await db.conn.commit()
    response = await client.get(
        "/api/runs", params={"scenario": scenario, "status": "pending", "limit": 2, "offset": 1},
    )
    assert response.status_code == 200
    assert [row["run_id"] for row in response.json()] == ["tie-z", "tie-a"]
    assert all(row["completed_at"] is None and row["error_message"] is None for row in response.json())
