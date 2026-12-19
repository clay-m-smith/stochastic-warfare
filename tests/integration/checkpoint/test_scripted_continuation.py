"""Typed scripted action continuation across fresh restore and live rewind."""

from __future__ import annotations

import copy
import json
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from numpy.random import Generator

from stochastic_warfare.core.types import Position
from stochastic_warfare.simulation.campaign import (
    CampaignConfig,
    CampaignManager,
    ScriptedActionDisposition,
)
from stochastic_warfare.simulation.engine import EngineConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

DATA = Path(__file__).resolve().parents[3] / "data"
ORIGIN, FIRST, LAST = (1000.0, 1000.0), (1300.0, 1200.0), (1500.0, 1400.0)


def _prepare(*, scheduled: bool = True) -> PreparedScenario:
    base = yaml.safe_load((DATA / "scenarios/test_scenario/scenario.yaml").read_text(encoding="utf-8"))
    config = CampaignScenarioConfig.model_validate({
        "name": "Scheduled position changes",
        "date": base["date"],
        "duration_hours": base["duration_hours"],
        "tick_duration_seconds": base["tick_duration_seconds"],
        "terrain": base["terrain"] | {"width_m": 100000},
        "sides": [
            dict(side=side, units=[dict(unit_type="m1a2", count=1, position=list(xy))])
            for side, xy in (("blue", (99000.0, 1000.0)), ("red", ORIGIN))
        ],
        "scripted_events": [
            dict(
                action_id=action_id,
                time_s=due,
                event_type="unit_teleport",
                unit_id="red_m1a2_0000",
                position=list(xy),
            )
            for action_id, due, xy in (("move_first", 20.0, FIRST), ("move_last", 30.0, LAST))
        ] if scheduled else [],
    })
    return SimulationRuntimeFactory().prepare_config(config, DATA, [AnalysisVariant(variant_id="positions")])


def _fresh(prepared: PreparedScenario) -> RuntimeSession:
    return prepared.build(
        "positions",
        seed=42,
        max_ticks=5,
        strict_mode=True,
        record_events=True,
        campaign_config=CampaignConfig(enable_strategic_movement=False),
    )


def _position(session: RuntimeSession) -> Position:
    (unit,) = session.context.units_by_side["red"]
    return unit.position


@pytest.mark.parametrize("partial_clock_write", [False, True])
def test_late_rewind_failure_closes_nontransactional_session(
    monkeypatch: pytest.MonkeyPatch,
    partial_clock_write: bool,
) -> None:
    live = _fresh(_prepare())
    assert not live.step()
    rewind = live.engine.checkpoint()
    assert not live.step() and not live.step()
    assert _position(live)[:2] == LAST
    error = RuntimeError("late writer failed")

    def fail(self: object, plan: object) -> None:
        if partial_clock_write:
            live.context.clock.set_tick_duration(timedelta(seconds=1))
        raise error

    with monkeypatch.context() as patch:
        owner = live.context if partial_clock_write else live.engine._battle
        patch.setattr(type(owner), "commit_state", fail)
        with pytest.raises(RuntimeError) as caught:
            live.engine.restore(rewind)
        assert caught.value is error
    # No new evidence or advancement is safe on a partially installed rewind.
    for operation in (
        live.engine.checkpoint,
        live.step,
        live.finalize,
        live.provenance,
        live.performance_execution_receipt,
        lambda: live.engine.restore(rewind),
    ):
        with pytest.raises(RuntimeError) as caught:
            operation()
        assert caught.value is error


def test_script_identity_rejects_lossy_json_conversion() -> None:
    session = _fresh(_prepare())
    # Bypass Pydantic frozen guard to prove runtime digest re-checks native types.
    object.__setattr__(session.context.scripted_events[0], "unit_id", b"red_m1a2_0000")
    with pytest.raises(ValueError, match="scripted event|Scripted event"):
        session.step()
    assert session.context.clock.tick_count == 0


def test_standalone_campaign_binds_schedule_once(rng: Generator) -> None:
    session = _fresh(_prepare())
    ctx = session.context
    owner = CampaignManager(ctx.event_bus, rng)
    unbound_plan = owner.stage_state(owner.get_state())
    assert owner.check_scripted_events(ctx, 20.0) == 1
    assert _position(session)[:2] == FIRST
    assert owner.scripted_action_record("move_first").disposition is ScriptedActionDisposition.COMMITTED
    assert owner.scripted_action_record("move_last").disposition is ScriptedActionDisposition.PENDING
    completed = owner.get_state()
    with pytest.raises(ValueError, match="schedule"):
        owner.commit_state(unbound_plan)
    assert owner.get_state() == completed
    assert owner.check_scripted_events(ctx, 20.0) == 0
    ctx.scripted_events.clear()
    with pytest.raises(ValueError, match="schedule changed"):
        owner.check_scripted_events(ctx, 30.0)


def test_automatic_checkpoint_at_deadline_already_contains_stop() -> None:
    config = _prepare().source_config
    config.duration_hours = 30 / 3600
    prepared = SimulationRuntimeFactory().prepare_config(config, DATA, [AnalysisVariant(variant_id="stop")])

    def fresh() -> RuntimeSession:
        return prepared.build(
            "stop",
            42,
            3,
            engine_config=EngineConfig(max_ticks=3, checkpoint_interval_ticks=3),
            campaign_config=CampaignConfig(enable_strategic_movement=False),
        )

    live = fresh()
    result = live.run_to_completion()
    assert result.victory_result.condition_type == "time_expired"
    (automatic,) = live.engine._checkpoints
    assert automatic == live.engine.get_state()
    restored = fresh()
    restored.engine.set_state(automatic)
    assert restored.engine.finalize() == result
    assert restored.step()
    assert restored.engine.checkpoint() == live.engine.checkpoint()


def test_typed_scripted_continuation_and_tamper_rejection() -> None:
    prepared = _prepare()
    live = _fresh(prepared)
    assert live.recorder is not None
    live.recorder.start()
    checkpoints: list[bytes] = []
    timeline = ((ORIGIN, []), (FIRST, [0]), (LAST, [0, 1]), (LAST, [0, 1]))
    for tick, (xy, completed) in enumerate(timeline, 1):
        assert not live.step()
        assert live.context.clock.elapsed.total_seconds() == tick * 10
        assert _position(live)[:2] == xy
        checkpoints.append(live.engine.checkpoint())
        scripted = json.loads(checkpoints[-1])["campaign"]["scripted_events"]
        assert scripted["completed"] == completed
        assert [a["disposition"] for a in scripted["actions"]] == [
            "committed" if i in completed else "pending" for i in range(2)
        ]

    # Rewind the live session before either change; resume fresh after each.
    for start, branch in enumerate((live, _fresh(prepared), _fresh(prepared))):
        assert branch.recorder is not None
        branch.recorder.start()
        branch.engine.restore(checkpoints[start])
        assert branch.engine.checkpoint() == checkpoints[start]
        for expected in checkpoints[start + 1 : -1]:
            assert not branch.step()
            assert branch.engine.checkpoint() == expected
        last = _position(branch)
        assert not branch.step()
        # Even reassigning the same coordinates would create a new Position.
        assert _position(branch) is last
        assert branch.engine.checkpoint() == checkpoints[-1]
        assert branch.recorder.events == live.recorder.events

    first = checkpoints[1]
    cursor = json.loads(first)["campaign"]["scripted_events"]
    assert isinstance(cursor["schedule_sha256"], str)
    assert cursor["actions"][0]["commit_time_s"] == 20.0
    assert cursor["actions"][0]["effect_receipt"]["to_position"][:2] == list(FIRST)
    assert cursor["actions"][1]["disposition"] == "pending"

    tampered_attempted = copy.deepcopy(cursor)
    tampered_attempted["actions"][1]["disposition"] = "attempted"
    tampered_failed = copy.deepcopy(cursor)
    tampered_failed["completed"] = []
    tampered_failed["actions"][0]["disposition"] = "failed"
    tampered_failed["actions"][0]["commit_time_s"] = None
    tampered_failed["actions"][0]["effect_receipt"] = None
    tampered_failed["actions"][0]["failure_reason"] = "forged failure"
    tampered_receipt = copy.deepcopy(cursor)
    tampered_receipt["actions"][0]["effect_receipt"]["distance_m"] = 999999.0
    tampered_commit_time = copy.deepcopy(cursor)
    tampered_commit_time["actions"][0]["commit_time_s"] = 19.0
    tampered_commit_time["actions"][0]["last_attempt_time_s"] = 19.0
    tampered_pre_due_commit = copy.deepcopy(cursor)
    tampered_pre_due_commit["completed"] = [0, 1]
    tampered_pre_due_commit["actions"][1] = {
        **tampered_pre_due_commit["actions"][1],
        "disposition": "committed",
        "attempt_count": 1,
        "last_attempt_time_s": 30.0,
        "commit_time_s": 30.0,
        "effect_receipt": {
            "action_type": "unit_teleport",
            "unit_id": "red_m1a2_0000",
            "from_position": [1300.0, 1200.0, 0.0],
            "to_position": [1500.0, 1400.0, 0.0],
            "distance_m": 282.842712474619,
        },
    }

    for invalid in (
        None,
        {"schedule_sha256": cursor["schedule_sha256"], "completed": [0]},
        cursor | {"schedule_sha256": "0" * 64},
        cursor | {"completed": [0, 0]},
        cursor | {"completed": [True]},
        cursor | {"completed": []},
        cursor | {"completed": [1]},
        tampered_attempted,
        tampered_failed,
        tampered_receipt,
        tampered_commit_time,
        tampered_pre_due_commit,
    ):
        forged = json.loads(first)
        if invalid is None:
            del forged["campaign"]["scripted_events"]
        else:
            forged["campaign"]["scripted_events"] = invalid
        position = _position(live)
        with pytest.raises(ValueError):
            live.engine.restore(json.dumps(forged).encode())
        assert _position(live) is position
        assert live.engine.checkpoint() == checkpoints[-1]

    # Legacy v118 checkpoints for a nonempty scripted schedule without
    # typed action disposition/receipt evidence must reject cleanly.
    legacy_missing_scripts = json.loads(first)
    legacy_missing_scripts["checkpoint_version"] = 118
    legacy_missing_scripts.pop("catalog_revision")
    del legacy_missing_scripts["campaign"]["scripted_events"]
    before_legacy = live.engine.checkpoint()
    with pytest.raises(ValueError, match="scripted event schedule"):
        live.engine.restore(
            json.dumps(legacy_missing_scripts).encode(),
            legacy_catalog_revision=live.engine.catalog_revision,
        )
    assert live.engine.checkpoint() == before_legacy

    empty = json.loads(_fresh(_prepare(scheduled=False)).engine.checkpoint())
    assert empty["checkpoint_version"] == 120
    assert empty["campaign"] == {"reinforcements": []}
