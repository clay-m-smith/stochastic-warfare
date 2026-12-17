"""Coexisting production sessions, not parallel work within a simulation tick."""

from contextlib import ExitStack
from pathlib import Path

from stochastic_warfare.simulation.engine import EngineConfig, SimulationRunResult
from stochastic_warfare.simulation.recorder import RecordedEvent
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

DATA = Path(__file__).resolve().parents[3] / "data"


def _prepare() -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate({
        "name": "Independent neutral sessions",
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


def _fresh(prepared: PreparedScenario, seed: int, limit: int) -> RuntimeSession:
    session = prepared.build(
        "baseline", seed=seed, max_ticks=limit, strict_mode=True, record_events=True,
        engine_config=EngineConfig(max_ticks=limit, snapshot_interval_ticks=1),
    )
    assert session.context.rng_manager.get_state()["master_seed"] == seed
    return session


def _terminal(session: RuntimeSession) -> tuple[SimulationRunResult, list[RecordedEvent], bytes]:
    result = session.finalize()
    assert result.authoritative
    assert session.recorder is not None
    # Both runs have two nonterminal ticks. Even a quiet event bus must
    # leave an ordered history, including a snapshot on each side of restore.
    assert [snapshot.tick for snapshot in session.recorder.snapshots] == [1, 2]
    # Keep immutable full checkpoint bytes (including RNG and snapshot payloads).
    return result, session.recorder.events, session.engine.checkpoint()


def test_interleaved_sessions_match_uninterrupted_serial_runs() -> None:
    prepared = _prepare()
    short, long = (42, 2), (73, 4)
    controls = []
    for seed, limit in (short, long):
        serial = _fresh(prepared, seed, limit)
        serial.run_to_completion()
        controls.append(_terminal(serial))
    censored, natural = controls
    assert censored[0].outcome.right_censored and censored[0].outcome.winner is None
    assert (censored[0].ticks_executed, censored[0].duration_s) == (2, 20)
    assert natural[0].outcome.natural_terminal and not natural[0].outcome.right_censored
    assert (natural[0].ticks_executed, natural[0].duration_s) == (3, 30)

    # Unlike run_to_completion(), step-driven callers own the subscriptions.
    with ExitStack() as stack:
        def start(seed: int, limit: int) -> RuntimeSession:
            session = _fresh(prepared, seed, limit)
            assert session.recorder is not None
            session.recorder.start()
            stack.callback(session.recorder.stop)
            return session

        a, b = start(*short), start(*long)
        assert not b.step()
        saved = b.engine.checkpoint()
        assert not a.step()
        assert b.engine.checkpoint() == saved
        assert not b.step()
        second = b.engine.checkpoint()
        assert not a.step()
        pending_cap = a.engine.checkpoint()

        resumed = start(*long)
        resumed.engine.restore(saved)
        assert resumed.engine.checkpoint() == saved
        assert a.engine.checkpoint() == pending_cap
        assert not resumed.step()
        assert resumed.engine.checkpoint() == second
        assert a.step()  # The cap terminates without advancing the clock.
        assert resumed.step()
        assert _terminal(a) == censored
        assert _terminal(resumed) == natural
        assert b.engine.checkpoint() == second
