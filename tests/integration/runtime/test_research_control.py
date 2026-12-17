"""Experiment controls exercised against a fresh, neutral production runtime."""

from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from pathlib import Path

import pytest

from stochastic_warfare.simulation.engine import RuntimeExecutionMode
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig
from stochastic_warfare.tools.research_control import ControlAction, ControlReceipt, ResearchController

DATA = Path(__file__).resolve().parents[3] / "data"


@pytest.fixture(scope="module")
def prepared() -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate({
        "name": "Neutral control",
        "date": "2001-01-01T00:00:00Z",
        "duration_hours": 1,
        "tick_duration_seconds": 10,
        "terrain": {"width_m": 100000, "height_m": 10000, "cell_size_m": 100, "terrain_type": "flat_desert"},
        "sides": [
            {"side": side, "units": [{"unit_type": "civilian_noncombatant", "count": 1, "position": [x, 1000]}]}
            for side, x in (("civilian", 99000), ("neutral", 1000))
        ],
        "victory_conditions": [{"type": "time_expired", "side": "draw", "params": {"max_duration_s": 30}}],
    })
    return SimulationRuntimeFactory().prepare_config(config, DATA, [AnalysisVariant(variant_id="baseline")])


def _apply(controller: ResearchController, action: ControlAction) -> ControlReceipt:
    return controller.execute(action, observed=controller.observe())


def _assert_stopped(controller: ResearchController) -> None:
    for action in ControlAction:
        with pytest.raises(RuntimeError, match="stopped"):
            _apply(controller, action)


def test_repeat_and_fresh_checkpoint_continuation(prepared: PreparedScenario) -> None:
    advance, save = ControlAction.ADVANCE, ControlAction.CHECKPOINT
    control = ResearchController(prepared, prepared.variant("baseline"), seed=42, max_ticks=3)
    start = control.observe()
    assert start.identity.source_fingerprint == prepared.source_fingerprint
    assert start.identity.config_fingerprint == prepared.variant("baseline").config_fingerprint
    assert start.roster_counts == (("civilian", 1), ("neutral", 1))
    assert (start.tick, start.elapsed_s) == (0, 0)
    with pytest.raises(FrozenInstanceError):
        start.tick = 1  # type: ignore[misc]

    actions = (advance, save, advance, save, advance)
    trace = [_apply(control, action) for action in actions]
    assert [(r.after.tick, r.after.elapsed_s) for r in trace] == [(1, 10), (1, 10), (2, 20), (2, 20), (3, 30)]
    assert all(r.after.outcome is None for r in trace[:-1])
    result = trace[-1].after.outcome
    assert result is not None and result.natural_terminal and not result.right_censored
    _assert_stopped(control)

    repeat = ResearchController(prepared, "baseline", 42, 3)
    assert [_apply(repeat, action) for action in actions] == trace
    saved = trace[1]
    assert saved.checkpoint and sha256(saved.checkpoint).hexdigest() == saved.checkpoint_sha256
    resumed = ResearchController(prepared, "baseline", 42, 3, resume=saved)
    assert resumed.observe() == saved.after
    with pytest.raises(ValueError, match="foreign"):
        resumed.execute(advance, observed=saved.after)
    # Compare full engine bytes (including RNG) immediately and after advancing.
    assert [_apply(resumed, action) for action in actions[1:]] == trace[1:]
    _assert_stopped(resumed)
    for seed, receipt in ((43, saved), (42, replace(saved, checkpoint=saved.checkpoint + b" "))):
        with pytest.raises(ValueError, match="checkpoint receipt"):
            ResearchController(prepared, "baseline", seed, 3, resume=receipt)


def test_receipt_distinguishes_authored_and_default_era(prepared: PreparedScenario) -> None:
    source = prepared.source_config
    assert prepared.authored_registry_id is None
    explicit = SimulationRuntimeFactory().prepare_config(
        source.model_copy(update={"era": source.era}), DATA, [AnalysisVariant(variant_id="baseline")],
    )
    assert explicit.authored_registry_id == source.era
    assert explicit.source_fingerprint == prepared.source_fingerprint
    receipt = _apply(ResearchController(prepared, "baseline", 42, 3), ControlAction.CHECKPOINT)
    with pytest.raises(ValueError, match="checkpoint receipt"):
        ResearchController(explicit, "baseline", 42, 3, resume=receipt)


def test_observation_consumed_even_without_clock_change_and_halt_is_local(prepared: PreparedScenario) -> None:
    controller = ResearchController(prepared, "baseline", 42, 1)
    initial = controller.observe()
    with pytest.raises(TypeError, match="ControlAction"):
        controller.execute("advance", observed=initial)  # type: ignore[arg-type]
    saved = controller.execute(ControlAction.CHECKPOINT, observed=initial)
    assert saved.after == initial and saved.after is not initial
    with pytest.raises(ValueError, match="Stale"):
        controller.execute(ControlAction.ADVANCE, observed=initial)
    assert controller.observe() is saved.after
    stopped = _apply(controller, ControlAction.HALT)
    assert stopped.after == replace(initial, halted=True)
    assert stopped.after.outcome is None and stopped.checkpoint is None
    _assert_stopped(controller)


def test_tick_cap_is_a_separate_no_clock_terminal_step(prepared: PreparedScenario) -> None:
    controller = ResearchController(prepared, "baseline", 42, 1)
    first = _apply(controller, ControlAction.ADVANCE)
    assert first.after.tick == 1 and first.after.outcome is None
    with pytest.raises(ValueError, match="Stale"):
        controller.execute(ControlAction.HALT, observed=first.before)
    cap = _apply(controller, ControlAction.ADVANCE)
    assert cap.after.tick == 1 and cap.after.elapsed_s == first.after.elapsed_s
    assert not cap.after.halted and cap.after.outcome is not None
    assert cap.after.outcome.right_censored and cap.after.outcome.winner is None
    _assert_stopped(controller)


def test_strict_failure_closes_control(prepared: PreparedScenario, monkeypatch: pytest.MonkeyPatch) -> None:
    original = RuntimeSession.step

    def fail_after_step(session: RuntimeSession) -> bool:
        assert session.engine.execution_mode is RuntimeExecutionMode.STRICT and session.recorder is None
        assert not original(session)
        raise RuntimeError("injected strict failure")

    monkeypatch.setattr(RuntimeSession, "step", fail_after_step)
    controller = ResearchController(prepared, "baseline", 42, 3)
    observed = controller.observe()
    with pytest.raises(RuntimeError, match="injected strict failure"):
        controller.execute(ControlAction.ADVANCE, observed=observed)
    for action in ControlAction:
        with pytest.raises(RuntimeError, match="unavailable"):
            controller.execute(action, observed=observed)
