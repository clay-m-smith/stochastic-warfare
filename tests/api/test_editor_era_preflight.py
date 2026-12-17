"""The editor checks the current era declaration, not runtime readiness."""

from __future__ import annotations

import pytest

from stochastic_warfare.core import era

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


async def _validate(client, **fields):
    config = {
        "name": "Archive inventory",
        "date": "2040-01-01",
        "duration_hours": 1,
        "terrain": {"width_m": 100, "height_m": 100},
        # Deliberately empty: preflight must not require a runnable roster.
        "sides": [{"side": "archivists", "units": []}, {"side": "visitors", "units": []}],
        **fields,
    }
    response = await client.post("/api/scenarios/validate", json={"config": config})
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("fields", [{}, {"era": "MODERN"}, {"era": "ww1"}])
async def test_default_and_registered_eras(client, fields):
    assert await _validate(client, **fields) == {"valid": True, "errors": []}


async def test_alias_uses_current_registration_and_clock(client, monkeypatch):
    # Registration changes are local to this test, never to a later request suite.
    monkeypatch.setattr(era, "_ERA_REGISTRY", era._ERA_REGISTRY.copy())
    alias = "editor-archive-clock"
    fields = {"era": alias.upper(), "tick_duration_seconds": 12}

    unknown = await _validate(client, **fields)
    assert unknown["valid"] is False
    assert any(f"Unknown era '{alias}'" in message for message in unknown["errors"])

    era.register_era_config(alias, era.EraConfig())
    assert await _validate(client, **fields) == {"valid": True, "errors": []}

    era.register_era_config(
        alias,
        era.EraConfig(tick_resolution_overrides=era.EraTickResolutionOverrides(tactical_s=3.0)),
    )
    conflict = await _validate(client, **fields)
    assert conflict == {
        "valid": False,
        "errors": ["tick_duration_seconds cannot be combined with era tick_resolution_overrides"],
    }
    assert await _validate(client, era=alias) == {"valid": True, "errors": []}


async def test_final_clock_interval_must_fit_in_calendar(client):
    # The duration fits, but not the additional uniform clock interval.
    result = await _validate(client, date="9999-12-31T22:59:59Z", tick_duration_seconds=2)
    assert result["valid"] is False
    assert any("execution horizon exceeds the calendar range" in message for message in result["errors"])


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"era": " modern "}, "era must be a non-empty trimmed string"),
        (
            {"era": "not-registered", "sides": [{"side": "visitors", "units": []}] * 2},
            "side names must be unique",
        ),
    ],
)
async def test_source_errors_precede_registry_lookup(client, fields, error):
    result = await _validate(client, **fields)
    assert result["valid"] is False
    assert any(error in message for message in result["errors"])
