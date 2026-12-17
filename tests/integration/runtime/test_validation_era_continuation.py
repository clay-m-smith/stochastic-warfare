"""Authored era survives validation projection, strict construction and replay."""

import json
from pathlib import Path

import pytest

from stochastic_warfare.core.era import Era
from stochastic_warfare.simulation.engine import RuntimeExecutionMode
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.validation.campaign_data import CampaignDataLoader

_DATA_ROOT = Path(__file__).resolve().parents[3] / "data"
_CAMPAIGN = """\
name: Civilian census
date: '2000-01-01T00:00:00Z'
duration_hours: 1
tick_resolution: {strategic_s: 1, operational_s: 1, tactical_s: 1}
terrain: {width_m: 100000, height_m: 2000, terrain_type: open_field}
sides:
  - side: civilian
    units: [{unit_type: civilian_noncombatant, count: 1, position: [1000, 1000]}]
  - side: neutral
    units: [{unit_type: civilian_noncombatant, count: 1, position: [99000, 1000]}]
"""


def _prepare(path: Path, era: str, *, weather: str = "") -> PreparedScenario:
    path.write_text(_CAMPAIGN + f"era: {era}\n" + weather, encoding="utf-8")
    loader = CampaignDataLoader()
    return SimulationRuntimeFactory().prepare_config(
        loader.to_scenario_config(loader.load(path)), _DATA_ROOT, [AnalysisVariant(variant_id="census")]
    )


def _build(prepared: PreparedScenario) -> RuntimeSession:
    session = prepared.build("census", seed=40, max_ticks=2, strict_mode=True, record_events=True)
    assert session.engine.execution_mode is RuntimeExecutionMode.STRICT
    assert session.recorder is not None
    session.recorder.start()
    return session


def _assert_inert(session: RuntimeSession) -> None:
    ctx = session.context
    (west,) = ctx.units_by_side["civilian"]
    (east,) = ctx.units_by_side["neutral"]
    assert east.position.easting - west.position.easting > 90_000
    for unit in (west, east):
        assert unit.unit_type == "civilian_noncombatant"
        assert not unit.equipment
        assert not ctx.unit_weapons.get(unit.entity_id)
        assert not ctx.unit_sensors.get(unit.entity_id)
    assert session.recorder is not None
    assert not session.recorder.events_of_type("EngagementEvent")


def test_initial_station_humidity_survives_checkpoint_only_until_weather_updates(tmp_path: Path) -> None:
    prepared = _prepare(tmp_path / "station.yaml", "WW1", weather="weather_conditions: {humidity: 0.25}\n")
    direct = _build(prepared)
    _assert_inert(direct)
    assert direct.context.weather_engine.current.humidity == 0.25
    initial = direct.engine.checkpoint()
    assert not direct.step()
    later = direct.engine.checkpoint()
    assert direct.context.weather_engine.current.humidity == 0.35
    finished = direct.step()
    assert direct.context.clock.tick_count == 2
    end = direct.engine.checkpoint()

    reader = _build(prepared)
    reader.engine.restore(later)
    assert reader.context.weather_engine.current.humidity == 0.35
    assert reader.engine.checkpoint() == later
    assert reader.step() == finished
    assert reader.engine.checkpoint() == end
    reader.engine.restore(initial)
    assert reader.context.weather_engine.current.humidity == 0.25
    assert reader.engine.checkpoint() == initial
    assert not reader.step()
    assert reader.engine.checkpoint() == later
    assert reader.step() == finished
    assert reader.engine.checkpoint() == end


def test_projected_campaign_era_survives_strict_continuation(tmp_path: Path) -> None:
    ww1 = _prepare(tmp_path / "first.yaml", "WW1")
    control = _build(ww1)
    modern = _build(_prepare(tmp_path / "second.yaml", "modern"))
    for session, era in ((control, Era.WW1), (modern, Era.MODERN)):
        _assert_inert(session)
        assert session.context.config.era == era.value
        assert session.context.era_runtime_contract.era is era

    assert control.step() is False
    _assert_inert(control)
    split = control.engine.checkpoint()
    saved = json.loads(split)["context"]
    assert saved["clock"]["tick_count"] == 1
    assert saved["era_runtime_contract"]["selected_registry_id"] == "ww1"
    assert saved["era_runtime_contract"]["era"] == "ww1"

    before = modern.engine.checkpoint()
    assert json.loads(before)["context"]["era_runtime_contract"]["era"] == "modern"
    with pytest.raises(ValueError, match="catalog_revision does not match the runtime catalog"):
        modern.engine.restore(split)
    assert modern.engine.checkpoint() == before

    resumed = _build(ww1)
    assert resumed.context.clock.tick_count == 0
    resumed.engine.restore(split)
    assert resumed.engine.checkpoint() == split
    _assert_inert(resumed)
    assert resumed.step() == control.step()
    for session in (resumed, control):
        _assert_inert(session)
        assert session.context.clock.tick_count == 2
    assert resumed.engine.checkpoint() == control.engine.checkpoint()
