"""Clock identity and top-level input boundaries for historical validation."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from stochastic_warfare.core import era
from stochastic_warfare.core.strict_yaml import load_campaign_yaml
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.scenario import (
    NON_RUNTIME_SCENARIO_ROOT_FIELDS,
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)
from stochastic_warfare.validation.campaign_data import CampaignDataLoader, HistoricalCampaign

_SOURCE = """\
name: Archive census
date: "2000-01-01"
duration_hours: 1
era: WW1
terrain: {width_m: 100, height_m: 100, terrain_type: open_field}
sides:
  - {side: archive, units: [{unit_type: civilian_noncombatant, count: 1}]}
  - {side: library, units: [{unit_type: civilian_noncombatant, count: 1}]}
"""
_CLOCK = "tick_duration_seconds"

# Independent of the implementation's field intersection. Adding or renaming a
# production field requires a reviewed disposition and a loader witness.
_PRESERVED = frozenset(
    """
    name date master_seed duration_hours latitude longitude era tick_duration_seconds tick_resolution
    weather_conditions terrain sides objectives victory_conditions reinforcements calibration_overrides
""".split()
)
# Neutral, production-valid declarations. Even an explicitly empty or null
# unsupported field must not disappear into the production default.
_REJECTED = {
    "behavior_rules": {"archive": "audit"},
    "cbrn_config": None,
    "commander_config": None,
    "communications": {},
    "deployment": {"mode": "legacy"},
    "dew_config": None,
    "escalation_config": None,
    "ew_config": None,
    "indirect_fire": {},
    "initial_ieds": [],
    "logistics": {},
    "population": None,
    "school_config": None,
    "scripted_events": [],
    "space_config": None,
    "unconventional": {},
}
_UNSUPPORTED = frozenset(_REJECTED.keys())


def test_every_production_root_has_a_reviewed_disposition():
    assert _PRESERVED.isdisjoint(_UNSUPPORTED)
    assert _PRESERVED | _UNSUPPORTED == CampaignScenarioConfig.model_fields.keys()
    assert _PRESERVED == CampaignScenarioConfig.model_fields.keys() & HistoricalCampaign.model_fields.keys()
    assert NON_RUNTIME_SCENARIO_ROOT_FIELDS.isdisjoint(CampaignScenarioConfig.model_fields)


def _refs(node):
    if isinstance(node, dict):
        if "$ref" in node:
            prefix, name = node["$ref"].rsplit("/", 1)
            assert prefix == "#/$defs"
            yield name
        for child in node.values():
            yield from _refs(child)
    elif isinstance(node, list):
        for child in node:
            yield from _refs(child)


def _nested_definitions(schema, roots):
    """Follow refs through arrays, unions and maps; don't count unrelated metadata types."""
    todo = {ref for name in roots for ref in _refs(schema["properties"][name])}
    found = {}
    while todo:
        name = todo.pop()
        if name not in found:
            found[name] = schema["$defs"][name]
            todo.update(_refs(found[name]))
    return found


def test_nested_projection_schema_has_no_unaccounted_field_loss():
    schemas = {}
    for mode in ("validation", "serialization"):
        direct = CampaignScenarioConfig.model_json_schema(mode=mode)
        imported = HistoricalCampaign.model_json_schema(mode=mode)
        assert set(imported["properties"]) & _UNSUPPORTED == set()
        schemas[mode] = children = _nested_definitions(direct, _PRESERVED)
        projected = _nested_definitions(imported, _PRESERVED)
        assert projected.keys() == children.keys()
        for name in _PRESERVED:
            assert set(_refs(imported["properties"][name])) == set(_refs(direct["properties"][name])), name
        for name, definition in children.items():
            assert projected[name] == definition, (mode, name)
        if mode == "validation":
            assert imported["properties"]["sides"]["items"]["not"] == {"required": ["roe_level"]}
            assert "not" not in direct["properties"]["sides"]["items"]
    # A newly input-only child field must not become accepted data that silently
    # disappears on serialization, even if the two loaders share the same type.
    lost = {
        (name, field)
        for name, definition in schemas["validation"].items()
        for field in definition.get("properties", {})
        if field not in schemas["serialization"].get(name, {}).get("properties", {})
    }
    assert lost == {("SideConfig", "roe_level")}


def test_all_preserved_fields_survive_file_projection_and_round_trip(tmp_path: Path):
    raw = dict(
        name="Community archive inspection",
        date="2014-09-03T04:05:06Z",
        duration_hours=11,
        latitude=42.125,
        longitude=-71.25,
        era="WW1",
        tick_duration_seconds=12,
        master_seed=73,
        tick_resolution=dict(strategic_s=120, operational_s=24, tactical_s=6),
        weather_conditions={"archive": {"observations": [23, 0, False]}},
        terrain=dict(width_m=100, height_m=100, terrain_type="open_field"),
        sides=[
            dict(side="archive", units=[dict(unit_type="civilian_noncombatant", count=1)]),
            dict(side="neutral", units=[dict(unit_type="civilian_noncombatant", count=1)]),
        ],
        objectives=[dict(objective_id="library", position=[22, 31], type="infrastructure", radius_m=17)],
        victory_conditions=[dict(type="time_expired", params={"max_duration_s": 73})],
        reinforcements=[dict(side="archive", arrival_time_s=19, units=[dict(unit_type="civilian_noncombatant")])],
        calibration_overrides=dict(defensive_sides=["neutral"]),
    )
    assert raw.keys() == _PRESERVED
    loader = CampaignDataLoader()
    path = tmp_path / "archive.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    direct = load_campaign_scenario_config(path)
    campaign = loader.load(path)
    for source in (campaign, HistoricalCampaign.model_validate_json(campaign.model_dump_json())):
        projected = loader.to_scenario_config(source)
        assert raw.keys() <= projected.model_fields_set
        for name in sorted(raw):
            assert getattr(source, name) == getattr(direct, name), name
            assert getattr(projected, name) == getattr(direct, name), name
        assert projected.model_dump_json() == direct.model_dump_json()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(pytest.param(k, _REJECTED[k], id=k) for k in sorted(_REJECTED)),
        pytest.param("escalation_config", {}, id="escalation_config-empty"),
    ],
)
def test_each_unsupported_production_root_is_rejected_by_name(tmp_path: Path, field: str, value: object):
    path = _write(tmp_path, **{field: value})
    assert field in load_campaign_scenario_config(path).model_fields_set
    with pytest.raises(ValidationError) as exc:
        CampaignDataLoader().load(path)
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [((field,), "extra_forbidden")]


@pytest.mark.test_evidence("behavioral_oracle")
def test_shipped_escalation_declaration_is_rejected_not_treated_as_omitted():
    path = Path(__file__).resolve().parents[3] / "data/scenarios/eastern_front_1943/scenario.yaml"
    raw = load_campaign_yaml(path.read_text(encoding="utf-8"))
    direct = load_campaign_scenario_config(path)
    declared = raw.pop("escalation_config")  # only the in-memory omission control
    assert isinstance(declared, dict) and declared and direct.escalation_config == declared

    loader = CampaignDataLoader()
    with pytest.raises(ValidationError) as exc:
        loader.load(path)  # unchanged shipped file
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("escalation_config",), "extra_forbidden")]

    control = loader.to_scenario_config(HistoricalCampaign.model_validate(raw))
    assert control.era == direct.era == "ww2"
    assert "escalation_config" not in control.model_fields_set
    assert control.model_dump() == direct.model_dump() | {"escalation_config": None}


def test_reports_all_unsupported_roots_together(tmp_path: Path):
    path = _write(tmp_path, **_REJECTED)
    assert _REJECTED.keys() <= load_campaign_scenario_config(path).model_fields_set
    with pytest.raises(ValidationError) as exc:
        CampaignDataLoader().load(path)
    assert {e["loc"] for e in exc.value.errors() if e["type"] == "extra_forbidden"} == {(k,) for k in _REJECTED}


def test_unvalidated_typed_update_cannot_drop_unsupported_roots():
    edited = HistoricalCampaign.model_validate(yaml.safe_load(_SOURCE)).model_copy(update=_REJECTED)
    with pytest.raises(ValidationError) as exc:
        CampaignDataLoader.to_scenario_config(edited)
    assert {e["loc"] for e in exc.value.errors() if e["type"] == "extra_forbidden"} == {(k,) for k in _REJECTED}
    with pytest.raises(PydanticSerializationError, match="behavior_rules"):
        edited.model_dump_json()


@pytest.mark.parametrize("value", [None, "WEAPONS_HOLD"])
def test_input_only_side_field_is_not_silently_discarded(tmp_path: Path, value):
    raw = yaml.safe_load(_SOURCE)
    raw["sides"][0]["roe_level"] = value
    path = _write(tmp_path, sides=raw["sides"])
    direct = load_campaign_scenario_config(path)
    assert "roe_level" in direct.sides[0].model_fields_set
    assert "roe_level" not in direct.model_dump()["sides"][0]  # compatibility-only in production
    with pytest.raises(ValidationError, match=r"sides\[0\]\.roe_level"):
        CampaignDataLoader().load(path)
    edited = HistoricalCampaign.model_validate(yaml.safe_load(_SOURCE))
    edited.sides[0].roe_level = value
    with pytest.raises(ValueError, match=r"sides\[0\]\.roe_level"):
        CampaignDataLoader.to_scenario_config(edited)
    with pytest.raises(PydanticSerializationError, match=r"sides\[0\]\.roe_level"):
        edited.model_dump_json()


def _write(tmp_path: Path, **fields: object) -> Path:
    path = tmp_path / "census.yaml"
    path.write_text(yaml.safe_dump(yaml.safe_load(_SOURCE) | fields), encoding="utf-8")
    return path


@pytest.mark.parametrize("fields", [{}, {_CLOCK: None}, {_CLOCK: 12}, {_CLOCK: 0.000001}])
def test_authored_clock_survives_normal_dump_and_projection(tmp_path: Path, fields: dict[str, object]) -> None:
    loader = CampaignDataLoader()
    campaign = loader.load(_write(tmp_path, **fields))
    dumped = campaign.model_dump()
    assert (_CLOCK in dumped) == (_CLOCK in fields)
    for source in (campaign, HistoricalCampaign.model_validate(dumped)):
        config = loader.to_scenario_config(source)
        assert config.era == "ww1"
        assert config.tick_duration_seconds == fields.get(_CLOCK)
        assert (_CLOCK in config.model_fields_set) == (_CLOCK in fields)


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize("value", [True, "12", 0, -1, float("nan"), 0.0000001])
def test_malformed_clock_cannot_be_laundered(tmp_path: Path, value: object) -> None:
    path = _write(tmp_path, **{_CLOCK: value})
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    for validate in (CampaignScenarioConfig.model_validate, HistoricalCampaign.model_validate):
        with pytest.raises(ValidationError) as exc:
            validate(raw)
        assert exc.value.errors()[0]["loc"] == (_CLOCK,)
    with pytest.raises(ValidationError, match=_CLOCK):
        CampaignDataLoader().load(path)


def test_edited_values_rejected_before_lossy_json_export():
    campaign = HistoricalCampaign.model_validate(yaml.safe_load(_SOURCE))
    campaign.tick_duration_seconds = float("nan")
    with pytest.raises(PydanticSerializationError, match="tick_duration_seconds.*finite"):
        campaign.model_dump_json()
    campaign.tick_duration_seconds = None
    assert HistoricalCampaign.model_validate_json(campaign.model_dump_json()).tick_duration_seconds is None
    campaign.terrain.features.append({"labels": {1: "first", "1": "second"}})
    with pytest.raises(PydanticSerializationError, match=r"terrain\.features\[0\]\.labels.*keys"):
        campaign.model_dump_json()


@pytest.mark.parametrize("field", ["tick_duration_second", "commander_config", "logistics", "deployment", "scripted_events"])
def test_unrepresented_root_fails_at_ingestion(tmp_path: Path, field: str) -> None:
    # Even an empty but explicitly declared runtime-only input is unsupported.
    value: object = [] if field == "scripted_events" else {}
    path = _write(tmp_path, **{field: value})
    with pytest.raises(ValidationError) as exc:
        CampaignDataLoader().load(path)
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [((field,), "extra_forbidden")]


def test_documented_metadata_stays_inert(tmp_path: Path) -> None:
    path = _write(tmp_path, id="archive-id", master_seed=7, sources=["census record"])
    loader = CampaignDataLoader()
    campaign = loader.load(path)
    assert campaign.sources == ["census record"]
    projected = loader.to_scenario_config(campaign)
    assert {"id", "sources"}.isdisjoint(projected.model_dump())
    assert projected.master_seed == campaign.master_seed == 7
    # A schema-consuming importer must be able to submit the same metadata.
    schema = HistoricalCampaign.model_json_schema(mode="validation")
    assert schema["additionalProperties"] is False
    assert {"id", "master_seed", "sources"} <= schema["properties"].keys()
    serialized = HistoricalCampaign.model_json_schema(mode="serialization")
    assert "id" not in serialized["properties"]
    assert "master_seed" in serialized["properties"]


@pytest.mark.parametrize("value", [None, True, -1, "73", 73.0])
def test_source_seed_is_an_optional_but_strict_declaration(tmp_path, value):
    path = _write(tmp_path, master_seed=value)
    for read in (CampaignDataLoader().load, load_campaign_scenario_config):
        with pytest.raises(ValueError, match="master_seed"):
            read(path)


@pytest.mark.parametrize("value", [None, 0, "2000-01-01", "2000-01-01T00:00:00"])
def test_legacy_start_requires_an_instant_even_when_date_exists(tmp_path, value):
    path = _write(tmp_path, start_time=value)
    for read in (CampaignDataLoader().load, load_campaign_scenario_config):
        with pytest.raises(ValueError, match="start_time"):
            read(path)


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("long_field", ["start_time", "date"])
def test_clock_alias_cannot_round_away_a_disagreement(tmp_path, quoted, long_field):
    path = tmp_path / "census.yaml"

    def stamp(name):
        v = "2000-01-01T00:00:00.123456" + ("7" if name == long_field else "") + "Z"
        return f"'{v}'" if quoted else v

    path.write_text(_SOURCE.replace('date: "2000-01-01"', f"date: {stamp('date')}\nstart_time: {stamp('start_time')}"))
    for read in (CampaignDataLoader().load, load_campaign_scenario_config):
        with pytest.raises(ValueError, match="start_time"):
            read(path)


def test_typed_clock_and_seed_edits_cannot_disappear_in_a_dump(tmp_path):
    path = _write(tmp_path, master_seed=73)
    for obj in (CampaignDataLoader().load(path), load_campaign_scenario_config(path)):
        edited = obj.model_copy(update={"start_time": "2001-01-01T00:00:00Z"})
        with pytest.raises(PydanticSerializationError, match="start_time"):
            edited.model_dump_json()
        obj.master_seed = None
        with pytest.raises(PydanticSerializationError, match="master_seed"):
            obj.model_dump_json()
        if isinstance(obj, HistoricalCampaign):
            with pytest.raises(ValueError, match="master_seed"):
                CampaignDataLoader.to_scenario_config(obj)


def test_exact_basic_iso_legacy_clock_is_not_an_invalid_precision(tmp_path):
    path = tmp_path / "census.yaml"
    path.write_text(_SOURCE.replace('date: "2000-01-01"', "start_time: '20010304T060607,12345600+0100'"))
    for read in (CampaignDataLoader().load, load_campaign_scenario_config):
        assert read(path).date == "2001-03-04T05:06:07.123456Z"


def test_subsecond_zone_offset_cannot_silently_become_utc(tmp_path):
    path = _write(tmp_path, start_time="2000-01-01T00:00:00+00:00:00.5")
    for read in (CampaignDataLoader().load, load_campaign_scenario_config):
        with pytest.raises(ValueError, match="start_time"):
            read(path)


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_uniform_interval_schema_excludes_nonpositive_seconds(mode: str) -> None:
    properties = HistoricalCampaign.model_json_schema(mode=mode)["properties"]
    branches = {branch["type"]: branch for branch in properties[_CLOCK]["anyOf"]}
    assert branches.keys() == {"number", "null"}
    assert branches["number"].get("exclusiveMinimum") == 0


@pytest.mark.parametrize("directory", ["golan_campaign", "falklands_campaign"])
def test_shipped_campaign_era_is_authored_on_both_factory_paths(directory: str) -> None:
    data = Path(__file__).resolve().parents[3] / "data"
    path = data / "scenarios" / directory / "scenario.yaml"
    loader = CampaignDataLoader()
    source = loader.load(path)
    config = loader.to_scenario_config(source)
    identity = {"era", _CLOCK}
    assert config.model_fields_set & identity == source.model_fields_set & identity
    assert "era" in source.model_fields_set and source.era == "modern"
    factory = SimulationRuntimeFactory()
    variants = [AnalysisVariant(variant_id="campaign-regression")]
    direct = factory.prepare(path, data, variants)
    projected = factory.prepare_config(config, data, variants)
    assert direct.authored_registry_id == projected.authored_registry_id == "modern"
    for prepared in (direct, projected):
        session = prepared.build("campaign-regression", seed=40, max_ticks=1, strict_mode=True)
        recorded = session.provenance().era_provenance
        assert (recorded.authored_registry_id, recorded.selected_registry_id, recorded.resolved_era) == (
            "modern",
            "modern",
            era.Era.MODERN,
        )


def test_prepared_clock_matches_direct_source(tmp_path: Path) -> None:
    path = _write(tmp_path, **{_CLOCK: 12})
    # The factory fingerprints a nonempty data root. No catalogs or simulation
    # session are needed to prepare and compare immutable clock contracts.
    data = tmp_path / "data"
    data.mkdir()
    (data / "note.txt").write_text("Census fixture", encoding="utf-8")
    variants = [AnalysisVariant(variant_id="census")]
    factory = SimulationRuntimeFactory()
    loader = CampaignDataLoader()
    direct = factory.prepare(path, data, variants).variant("census")
    projected = factory.prepare_config(
        loader.to_scenario_config(loader.load(path)),
        data,
        variants,
    ).variant("census")
    clock = projected.era_runtime_contract
    assert clock == direct.era_runtime_contract
    assert clock.selected_registry_id == "ww1"
    assert (clock.strategic_s, clock.operational_s, clock.tactical_s) == (12.0, 12.0, 12.0)


def test_registered_era_clock_conflict_still_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(era, "_ERA_REGISTRY", era._ERA_REGISTRY.copy())
    era.register_era_config(
        "census-clock",
        era.EraConfig(
            era=era.Era.WW1,
            tick_resolution_overrides=era.EraTickResolutionOverrides(tactical_s=3.0),
        ),
    )
    loader = CampaignDataLoader()
    factory = SimulationRuntimeFactory()
    variants = [AnalysisVariant(variant_id="census")]
    path = _write(tmp_path, era="census-clock")
    control = factory.prepare_config(loader.to_scenario_config(loader.load(path)), tmp_path, variants)
    assert control.variant("census").era_runtime_contract.tactical_s == 3.0
    path = _write(tmp_path, era="census-clock", **{_CLOCK: 12})
    with pytest.raises(ValueError, match="tick_duration_seconds cannot be combined with era"):
        factory.prepare_config(loader.to_scenario_config(loader.load(path)), tmp_path, variants)


def test_discarding_authored_era_or_clock_cannot_silently_fallback() -> None:
    raw = yaml.safe_load(_SOURCE) | {_CLOCK: 12}
    campaign = HistoricalCampaign.model_validate(raw)
    campaign.model_fields_set.discard("era")
    with pytest.raises(ValueError, match="era"):
        CampaignDataLoader.to_scenario_config(campaign)
    with pytest.raises(PydanticSerializationError, match="era"):
        campaign.model_dump_json()

    constructed_fields = {k: v for k, v in dict(HistoricalCampaign.model_validate(raw)).items() if k != "master_seed"}
    constructed = HistoricalCampaign.model_construct(_fields_set=set(), **constructed_fields)
    with pytest.raises(ValueError, match="era"):
        CampaignDataLoader.to_scenario_config(constructed)

    clock_campaign = HistoricalCampaign.model_validate(raw)
    clock_campaign.model_fields_set.discard(_CLOCK)
    with pytest.raises(ValueError, match=_CLOCK):
        CampaignDataLoader.to_scenario_config(clock_campaign)
    with pytest.raises(PydanticSerializationError, match=_CLOCK):
        clock_campaign.model_dump_json()

    for bad_era in (None, "", " ww1 ", 7):
        mutated = HistoricalCampaign.model_validate(raw)
        mutated.era = bad_era  # type: ignore[assignment]
        with pytest.raises(ValueError, match="era"):
            CampaignDataLoader.to_scenario_config(mutated)
        with pytest.raises(PydanticSerializationError, match="era"):
            mutated.model_dump_json()

    uppercase = HistoricalCampaign.model_validate(raw)
    uppercase.era = "WW1"
    assert uppercase.model_dump()["era"] == "ww1"
    assert "era" not in uppercase.model_dump(exclude={"era"})
    assert CampaignDataLoader.to_scenario_config(uppercase).era == "ww1"

    with pytest.raises(TypeError, match="HistoricalCampaign"):
        CampaignDataLoader.to_scenario_config(raw)  # type: ignore[arg-type]


def test_validation_projection_never_consults_era_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loader = CampaignDataLoader()
    # Disable the global era registry completely; validation load and projection
    # must never perform a validation-owned registry lookup.
    monkeypatch.setattr(era, "_ERA_REGISTRY", None)
    for authored, normalized in (
        ("WW1", "ww1"),
        ("WW2", "ww2"),
        ("Custom-Unregistered-Era", "custom-unregistered-era"),
    ):
        path = _write(tmp_path, era=authored)
        campaign = loader.load(path)
        assert campaign.era == normalized
        assert "era" in campaign.model_fields_set
        projected = loader.to_scenario_config(campaign)
        assert projected.era == normalized
        assert "era" in projected.model_fields_set

    # Resolution happens only at SimulationRuntimeFactory.prepare_config.
    data = tmp_path / "data"
    data.mkdir()
    (data / "note.txt").write_text("Fixture", encoding="utf-8")
    unknown_cfg = loader.to_scenario_config(loader.load(_write(tmp_path, era="Custom-Unregistered-Era")))
    with pytest.raises(TypeError):
        SimulationRuntimeFactory().prepare_config(unknown_cfg, data, [AnalysisVariant(variant_id="campaign-validation")])


@pytest.mark.parametrize(
    ("relative_path", "expected_era", "physical_era"),
    [
        ("eras/ww2/scenarios/kursk/scenario.yaml", "ww2", era.Era.WW2),
        ("eras/ww1/scenarios/cambrai/scenario.yaml", "ww1", era.Era.WW1),
    ],
    ids=["kursk-ww2", "cambrai-ww1"],
)
def test_shipped_non_modern_historical_campaigns_preserve_era_through_factory(
    relative_path: str,
    expected_era: str,
    physical_era: era.Era,
) -> None:
    from stochastic_warfare.validation.campaign_runner import CampaignRunner, CampaignRunnerConfig

    data = Path(__file__).resolve().parents[3] / "data"
    path = data / relative_path
    loader = CampaignDataLoader()
    campaign = loader.load(path)
    assert campaign.era == expected_era
    assert "era" in campaign.model_fields_set
    assert campaign.documented_outcomes
    assert campaign.sources

    projected = loader.to_scenario_config(campaign)
    assert projected.era == expected_era
    assert "era" in projected.model_fields_set
    assert not hasattr(projected, "documented_outcomes")

    factory = SimulationRuntimeFactory()
    direct = factory.prepare(path, data, [AnalysisVariant(variant_id="campaign-validation")])
    via_runner = CampaignRunner(CampaignRunnerConfig(data_dir=str(data))).prepare(campaign)

    assert direct.authored_registry_id == via_runner.authored_registry_id == expected_era
    direct_variant = direct.variant("campaign-validation")
    runner_variant = via_runner.variant("campaign-validation")
    assert runner_variant.era_config == direct_variant.era_config
    assert runner_variant.era_config.era is physical_era
    assert runner_variant.era_runtime_contract == direct_variant.era_runtime_contract
    assert runner_variant.era_runtime_contract.selected_registry_id == expected_era
    assert runner_variant.config_fingerprint == direct_variant.config_fingerprint
