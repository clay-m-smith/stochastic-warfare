"""Inline API proof for Phase 141 validated scan scheduling and unsupported LOD.

Scan scheduling is accepted in production after achieving a schema-2 reload-
verified `PASS` in `phase141-performance-semantics-v1`. LOD and non-default LOD
tuning intervals honestly retain `unsupported_failed_semantic_validation` and
fail closed at the inline run boundary without persisting runs.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient
import pytest

from stochastic_warfare.simulation.performance_flags import (
    LOD_RUNTIME_COMPATIBILITY_DEFAULTS,
)


pytestmark = [pytest.mark.api, pytest.mark.asyncio]


def _inline_config(calibration_overrides: dict[str, object]) -> dict[str, object]:
    return {
        "name": "Phase 141 inline model-control boundary",
        "date": "2025-01-01",
        "duration_hours": 1.0,
        "terrain": {
            "width_m": 5_000,
            "height_m": 5_000,
            "cell_size_m": 100,
        },
        "sides": [
            {
                "side": "blue",
                "units": [{"unit_type": "m1a2", "count": 1}],
            },
            {
                "side": "red",
                "units": [{"unit_type": "t72m", "count": 1}],
            },
        ],
        "calibration_overrides": calibration_overrides,
    }


async def test_inline_run_accepts_validated_scan_scheduling(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/api/runs/from-config",
        json={
            "config": _inline_config({"enable_scan_scheduling": True, "enable_lod": False}),
            "seed": 141,
            "max_ticks": 1,
        },
    )

    assert response.status_code == 202
    assert response.json()["run_id"]


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    (
        ("enable_lod", True),
        *tuple(
            (field_name, default_value + 1)
            for field_name, default_value in LOD_RUNTIME_COMPATIBILITY_DEFAULTS.items()
        ),
    ),
)
async def test_inline_run_rejects_unsupported_lod_controls_without_persisting(
    client: AsyncClient,
    app: Any,
    field_name: str,
    invalid_value: bool | int,
) -> None:
    before_count = await app.state.db.count_runs()

    response = await client.post(
        "/api/runs/from-config",
        json={
            "config": _inline_config({field_name: invalid_value}),
            "seed": 141,
            "max_ticks": 1,
        },
    )

    assert response.status_code == 422
    assert field_name in response.text
    assert "unsupported" in response.text.lower()
    assert await app.state.db.count_runs() == before_count
