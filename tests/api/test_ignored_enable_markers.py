"""Retired switch names are errors in their source fields, not on/off controls."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from api.routers.scenarios import router
from stochastic_warfare.simulation.scenario_config import (
    load_campaign_scenario_config,
    parse_campaign_scenario_config,
)

pytestmark = pytest.mark.api
MARKERS = [
    ("escalation_config", "enable_escalation"),
    ("dew_config", "enable_dew"),
    ("dew_config", "enable_laser"),
]


def _filing(**fields):
    return {
        "name": "Archive filing",
        "date": "2040-01-01",
        "duration_hours": 1,
        "terrain": {"width_m": 100, "height_m": 100},
        "sides": [{"side": "readers", "units": []}, {"side": "clerks", "units": []}],
        **fields,
    }


async def _validate(filing):
    # Exercise the production route and response serialization without starting
    # the application's database or run manager.
    app = FastAPI()
    app.include_router(router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/scenarios/validate", json={"config": filing})
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(("block", "key"), MARKERS)
@pytest.mark.parametrize("value", [False, True, None, "archived"])
def test_parse_rejects_retired_key_on_presence(block, key, value):
    with pytest.raises(ValidationError) as exc:
        parse_campaign_scenario_config(_filing(**{block: {key: value}}))
    assert any(f"{block}.{key}" in error["msg"] for error in exc.value.errors())


@pytest.mark.asyncio
@pytest.mark.parametrize(("block", "key"), MARKERS)
async def test_validate_does_not_approve_false_switch(block, key):
    result = await _validate(_filing(**{block: {key: False}}))
    assert result["valid"] is False, result
    assert result["errors"] == [
        f"('{block}',): Value error, Declaration rejected: {block}.{key} is not an on/off switch."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"escalation_config": None, "dew_config": None},
        {"escalation_config": {}, "dew_config": {}},
        {"sources": {"enable_escalation": False, "enable_dew": None, "enable_laser": "index"}},
    ],
)
async def test_unchanged_source_shapes_and_disjoint_metadata(fields):
    filing = _filing(**fields)
    parsed = parse_campaign_scenario_config(filing)
    assert parsed.escalation_config == fields.get("escalation_config")
    assert parsed.dew_config == fields.get("dew_config")
    assert await _validate(filing) == {"valid": True, "errors": []}


def test_existing_source_model_revalidation_rejects_added_marker():
    source = parse_campaign_scenario_config(_filing(dew_config={}))
    source.dew_config["enable_dew"] = False
    with pytest.raises(ValidationError, match=r"dew_config\.enable_dew"):
        load_campaign_scenario_config(source_config=source)
