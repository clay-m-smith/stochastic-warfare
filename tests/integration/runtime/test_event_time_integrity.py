"""Production regression for logical time on recorded resolution events."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.recorder import RecordedEvent
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from tests.integration.targeting.test_engagement_owner_arbitration import (
    _OWNER_CASES,
    _prepare as _prepare_owner_case,
)

_DATA_DIR = Path(__file__).resolve().parents[3] / "data"
_MAX_STEPS = 4


def _matches_resolution_event(event: RecordedEvent, path: str) -> bool:
    if path == "auto-resolve":
        return (
            event.event_type == "UnitDestroyedEvent"
            and event.data.get("cause") == "auto_resolve"
        )
    return (
        event.event_type == "EngagementEvent"
        and event.data.get("ammo_type") == "aggregate"
    ) or (
        event.event_type == "DamageEvent"
        and event.data.get("damage_type") == "aggregate_casualties"
    )


def _events(session: RuntimeSession) -> list[RecordedEvent]:
    assert session.recorder is not None
    return session.recorder.events


@pytest.mark.parametrize("path", ("auto-resolve", "aggregate"))
def test_resolution_events_record_and_replay_exact_logical_time(path: str) -> None:
    if path == "auto-resolve":
        # Initial forces start apart and first make contact during a step.
        variant_id = "event-time-auto-resolve"
        prepared = SimulationRuntimeFactory().prepare(
            _DATA_DIR / "scenarios/test_campaign_logistics/scenario.yaml",
            _DATA_DIR,
            (AnalysisVariant(variant_id=variant_id),),
        )
        seed = 42
        battle_config = BattleConfig(
            auto_resolve_enabled=True,
            auto_resolve_max_units=9,
        )
    else:
        # Reuse the existing synthetic WW1 case, which also emits volley events.
        case = next(case for case in _OWNER_CASES if case.name == "hand_grenade")
        prepared = _prepare_owner_case(case)
        variant_id = f"{case.name}-standoff-on"
        seed = 115
        battle_config = BattleConfig(engagement_range_m=60_000.0)

    def build() -> RuntimeSession:
        session = prepared.build(
            variant_id,
            seed=seed,
            max_ticks=_MAX_STEPS + 1,
            record_events=True,
            battle_config=battle_config,
            strict_mode=True,
        )
        assert session.recorder is not None
        session.recorder.start()
        return session

    control = build()
    restored = build()
    for _ in range(_MAX_STEPS):
        before = control.engine.checkpoint()
        prefix = _events(control)
        terminal = control.step()
        events = _events(control)
        selected = [
            event for event in events[len(prefix):]
            if _matches_resolution_event(event, path)
        ]
        if selected:
            break
        if terminal:
            pytest.fail(f"Production terminated without recording {path} events")
    else:
        pytest.fail(f"No {path} events recorded within {_MAX_STEPS} production steps")

    logical_time = control.context.clock.current_time
    assert logical_time.utcoffset() == timedelta(0)
    expected_types = (
        {"UnitDestroyedEvent"} if path == "auto-resolve"
        else {"EngagementEvent", "DamageEvent"}
    )
    assert {event.event_type for event in selected} == expected_types

    after = control.engine.checkpoint()
    # Verify that restore loads already-recorded events into a fresh recorder.
    restored.engine.restore(after)
    assert restored.engine.checkpoint() == after
    assert _events(restored) == events

    # Rewind and repeat the triggering step to prove deterministic continuation.
    restored.engine.restore(before)
    assert restored.engine.checkpoint() == before
    assert _events(restored) == prefix
    assert restored.step() == terminal
    assert restored.context.clock.current_time == logical_time
    assert _events(restored) == events
    assert restored.engine.checkpoint() == after

    for event in selected:
        assert event.timestamp == logical_time, event.event_type
        assert event.timestamp.utcoffset() == timedelta(0), event.event_type
