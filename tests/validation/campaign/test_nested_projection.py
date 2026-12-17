"""Validation must reject bad source values before projection can discard them."""

from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from stochastic_warfare.simulation.scenario import (
    TerrainConfig,
    load_campaign_scenario_config,
    parse_campaign_scenario_config,
)
from stochastic_warfare.validation.campaign_data import CampaignDataLoader, HistoricalCampaign
from stochastic_warfare.validation.contracts import HistoricalMetric

_CENSUS = """\
name: Stationary census
date: "2000-01-01"
duration_hours: 1
terrain: {width_m: 100, height_m: 200, cell_size_m: 25, terrain_type: open_field}
sides:
  - {side: civilian, units: []}
  - {side: archive, units: []}
documented_outcomes: [{name: visitors, value: 0}]
sources: [visitor register]
id: census
"""


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [("cellsize_m", 25, "extra_forbidden"), ("width_m", "100", "float_type")],
)
def test_bad_nested_source_fails_at_load(tmp_path: Path, key: str, value: object, error: str) -> None:
    raw = yaml.safe_load(_CENSUS)
    raw["terrain"].pop("cell_size_m")
    raw["terrain"][key] = value
    path = tmp_path / "census.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    for ingest in (load_campaign_scenario_config, CampaignDataLoader().load):
        with pytest.raises(ValidationError) as exc:
            ingest(path)
        assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("terrain", key), error)]


def test_typed_fields_and_evidence_stay_distinct(tmp_path: Path) -> None:
    path = tmp_path / "census.yaml"
    path.write_text(_CENSUS, encoding="utf-8")
    raw = yaml.safe_load(_CENSUS)
    direct = parse_campaign_scenario_config(raw)
    metric = HistoricalMetric(name="visitors", value=0)
    loader = CampaignDataLoader()
    loaded = loader.load(path)
    typed = HistoricalCampaign.model_validate(raw | {"terrain": direct.terrain, "documented_outcomes": [metric]})
    for campaign in (loaded, typed, HistoricalCampaign.model_validate(typed.model_dump())):
        assert campaign.terrain.cell_size_m == 25
        assert campaign.documented_outcomes == [metric]
        assert campaign.sources == ["visitor register"]
        assert "id" not in campaign.model_dump()
        assert loader.to_scenario_config(campaign) == direct


def test_runtime_ignores_but_validation_checks_evidence() -> None:
    raw = yaml.safe_load(_CENSUS)
    raw["documented_outcomes"][0]["tolerance_factor"] = 0
    assert parse_campaign_scenario_config(raw).name == "Stationary census"
    with pytest.raises(ValidationError) as exc:
        HistoricalCampaign.model_validate(raw)
    assert exc.value.errors()[0]["loc"] == ("documented_outcomes", 0, "tolerance_factor")


def test_typed_input_cannot_bypass_source_validation() -> None:
    raw = yaml.safe_load(_CENSUS)
    raw["terrain"] = parse_campaign_scenario_config(raw).terrain
    raw["sides"][0]["experience_level"] = "0.5"
    with pytest.raises(ValidationError) as exc:
        HistoricalCampaign.model_validate(raw)
    assert exc.value.errors()[0]["loc"] == ("sides", 0, "experience_level")


def test_non_json_yaml_is_not_a_typed_shortcut(tmp_path: Path) -> None:
    path = tmp_path / "census.yaml"
    path.write_text(_CENSUS + "weather_conditions: {observed: 2000-01-01}\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="unrepresentable runtime source: date"):
        CampaignDataLoader().load(path)


def test_projection_rechecks_an_edited_typed_child() -> None:
    campaign = HistoricalCampaign.model_validate(yaml.safe_load(_CENSUS))
    campaign.terrain = campaign.terrain.model_copy(update={"width_m": "100"})
    with pytest.raises(ValidationError) as exc:
        CampaignDataLoader.to_scenario_config(campaign)
    assert exc.value.errors()[0]["loc"] == ("terrain", "width_m")


@pytest.mark.parametrize(
    "ingest", [load_campaign_scenario_config, CampaignDataLoader().load], ids=["direct", "historical"],
)
@pytest.mark.parametrize(
    ("weather", "location"),
    [
        ('{1: first, "1": second}', r"weather_conditions"),
        ("{1: first}", r"weather_conditions"),
        ('{readings: [{1: first, "1": second}]}', r"weather_conditions\.readings\[0\]"),
    ],
)
def test_yaml_mapping_keys_are_not_stringified(
    tmp_path: Path, ingest: Callable[[Path], object], weather: str, location: str,
) -> None:
    path = tmp_path / "census.yaml"
    path.write_text(_CENSUS + f"weather_conditions: {weather}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=location):
        ingest(path)


def test_string_keys_and_inert_metadata_remain_compatible(tmp_path: Path) -> None:
    path = tmp_path / "census.yaml"
    raw = yaml.safe_load(_CENSUS)
    readings = {"1": "first", "01": "second"}
    raw["terrain"]["features"] = [{"readings": [readings]}]
    raw["weather_conditions"] = {"readings": [readings]}
    raw["weather"] = {1: "legacy entry", "1": "other legacy entry"}
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    loader = CampaignDataLoader()
    campaign = loader.load(path)
    direct = load_campaign_scenario_config(path)
    for config in (
        direct, campaign, loader.to_scenario_config(campaign), load_campaign_scenario_config(source_config=direct),
    ):
        assert config.weather_conditions == {"readings": [readings]}
        assert config.terrain.features == [{"readings": [readings]}]


def test_mapping_keys_inside_typed_children_are_checked_before_projection() -> None:
    raw = yaml.safe_load(_CENSUS)
    campaign = HistoricalCampaign.model_validate(raw)
    campaign.terrain.features.append({"samples": [{1: "first", "1": "second"}]})
    with pytest.raises(ValueError, match=r"terrain\.features\[0\]\.samples\[0\]"):
        HistoricalCampaign.model_validate(raw | {"terrain": campaign.terrain})
    with pytest.raises(ValueError, match=r"terrain\.features\[0\]\.samples\[0\]"):
        CampaignDataLoader.to_scenario_config(campaign)


def test_direct_typed_source_rejects_an_edited_mapping_before_json_export() -> None:
    config = parse_campaign_scenario_config(yaml.safe_load(_CENSUS))
    config.terrain.features.append({"samples": [{1: "first", "1": "second"}]})
    with pytest.raises(ValueError, match=r"terrain\.features\[0\]\.samples\[0\]"):
        load_campaign_scenario_config(source_config=config)


def test_historical_validation_schema_closes_only_the_modeled_terrain_record() -> None:
    schema = HistoricalCampaign.model_json_schema(mode="validation")
    terrain_ref = schema["properties"]["terrain"]["$ref"].split("/")[-1]
    for terrain in (schema["$defs"][terrain_ref], TerrainConfig.model_json_schema(mode="validation")):
        assert terrain.get("additionalProperties") is False
        assert terrain["properties"]["features"]["items"]["additionalProperties"] is True
