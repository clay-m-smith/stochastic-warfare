"""Source validation and shared-factory binding for optional scenario settings."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from stochastic_warfare.escalation.ladder import (
    DesperationWeights,
    EscalationLadderConfig,
)
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)

_DATA = Path(__file__).resolve().parents[3] / "data"
_SOURCE = _DATA / "scenarios/taiwan_strait/scenario.yaml"
_VARIANT = AnalysisVariant(variant_id="baseline")


def test_factory_binds_authored_ladder_instead_of_defaults() -> None:
    prepared = SimulationRuntimeFactory().prepare(_SOURCE, _DATA, [_VARIANT])
    authored = prepared.source_config.escalation_config
    assert authored is not None
    assert authored["entry_thresholds"] != EscalationLadderConfig().entry_thresholds
    session = prepared.build(_VARIANT.variant_id, seed=42, max_ticks=1)
    actual = session.context.escalation_engine._config
    assert actual.entry_thresholds == authored["entry_thresholds"]
    assert actual.hysteresis_factor == authored["hysteresis_factor"] == 0.65
    assert actual.cooldown_s == authored["cooldown_s"] == 14400
    assert actual.desperation_weights == DesperationWeights()


@pytest.mark.parametrize("block", [None, {}])
def test_factory_preserves_null_and_empty_ladder_contract(block: dict | None) -> None:
    source = load_campaign_scenario_config(_SOURCE)
    source.escalation_config = block
    prepared = SimulationRuntimeFactory().prepare_config(source, _DATA, [_VARIANT])
    assert prepared.source_config.escalation_config == block
    session = prepared.build(_VARIANT.variant_id, seed=42, max_ticks=1)
    ladder = session.context.escalation_engine
    if block is None:
        assert ladder is None
    else:
        assert ladder._config == EscalationLadderConfig()


@pytest.mark.parametrize(
    "block",
    [
        {"cooldown": 1},
        {"cooldown_s": -1},
        {"cooldown_s": True},
        {"cooldown_s": "3600"},
        {"cooldown_s": float("inf")},
        {"hysteresis_factor": False},
        {"hysteresis_factor": "0.7"},
        {"hysteresis_factor": -0.1},
        {"hysteresis_factor": 1.1},
        {"hysteresis_factor": float("nan")},
        {"entry_thresholds": [0] * 10},
        {"entry_thresholds": [0] * 12},
        {"entry_thresholds": [0.1] * 11},
        {"entry_thresholds": [0] * 9 + [0.2, 0.1]},
        {"entry_thresholds": [0] * 10 + [False]},
        {"entry_thresholds": [0] * 10 + ["0.9"]},
        {"entry_thresholds": [0] * 10 + [float("inf")]},
        {"desperation_weights": {"unknown": 0}},
        {"desperation_weights": {"casualty": "0.30"}},
        {"desperation_weights": {"supply": -0.1}},
        {"desperation_weights": {"morale": 1.1}},
        {"desperation_weights": {"political": float("nan")}},
        {"desperation_weights": {"stalemate_normalize_s": True}},
        {"desperation_weights": {"stalemate_normalize_s": 0}},
        {"desperation_weights": {"stalemate_normalize_s": float("inf")}},
        {"desperation_weights": {"casualty": 0}},
    ],
)
def test_invalid_ladder_is_rejected_before_construction(block: dict) -> None:
    field = next(iter(block))
    with pytest.raises(ValidationError, match=field):
        EscalationLadderConfig.model_validate(block)
    with pytest.raises(ValidationError, match="escalation_config"):
        CampaignScenarioConfig.model_validate(_scenario(escalation_config=block))


@pytest.mark.parametrize("condition", ["ceasefire", "armistice"])
def test_scenario_rejects_unsupported_victory_condition(condition: str) -> None:
    with pytest.raises(ValidationError, match=condition):
        CampaignScenarioConfig.model_validate(_scenario(victory_conditions=[{"type": condition}]))


def _scenario(**fields: object) -> dict:
    return {
        "name": "Source contract",
        "date": "2040-01-01",
        "duration_hours": 1,
        "terrain": {"width_m": 100, "height_m": 100},
        "sides": [{"side": "readers", "units": []}, {"side": "clerks", "units": []}],
        **fields,
    }
