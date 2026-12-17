"""Production-path behavioral tests for Phase 120 / REM-033 surrender & POW lifecycle."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.events import Event
from stochastic_warfare.core.rng import ModuleId
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.capabilities import CombatPowerCalculator
from stochastic_warfare.logistics.prisoners import PrisonerStatus
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.morale.events import SurrenderEvent
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import EngineConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
)

DATA_DIR = Path("data")
LOGISTICS_SCENARIO = Path("data/scenarios/test_campaign_logistics/scenario.yaml")
CLASS_I = int(SupplyClass.CLASS_I)
BLUE_CAPTOR_ID = "blue_us_rifle_squad_0000"
RED_UNIT_0 = "red_bmp1_0000"
RED_UNIT_1 = "red_bmp1_0001"


def _item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _surrender_scenario_payload(
    *,
    blue_position: list[float] | None = None,
    red_position: list[float] | None = None,
    red_morale_initial: str = "BROKEN",
    with_logistics: bool = True,
    with_depot: bool = True,
    route_condition: float = 1.0,
    blue_rations: float = 100.0,
    blue_water: float = 200.0,
    blue_unit_type: str = "us_rifle_squad",
    red_unit_type: str = "bmp1",
    blue_count: int = 6,
    red_count: int = 4,
    duration_hours: float = 48.0,
    tick_duration_seconds: float = 3600.0,
    update_interval_seconds: float = 3600.0,
    calibration_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = load_campaign_scenario_config(LOGISTICS_SCENARIO).model_dump(mode="python")
    payload["name"] = "Phase 120 Surrender and POW Lifecycle"
    payload["duration_hours"] = duration_hours
    payload["tick_duration_seconds"] = tick_duration_seconds
    payload.pop("tick_resolution", None)
    payload["reinforcements"] = []
    payload["victory_conditions"] = [{"type": "time_expired"}]
    payload["deployment"] = {"mode": "manual"}
    payload["terrain"]["width_m"] = 20_000
    payload["terrain"]["height_m"] = 20_000
    payload["behavior_rules"] = {
        "blue": {"hold_position": True},
        "red": {"hold_position": True},
    }
    payload["calibration_overrides"] = {
        "visibility_m": 10_000.0,
        "roe_level": "WEAPONS_HOLD",
        "rout_cascade_base_chance": 0.0,
        "morale": {
            "base_degrade_rate": 0.0,
            "base_recover_rate": 0.0,
            "casualty_weight": 0.0,
            "suppression_weight": 0.0,
            "leadership_weight": 0.0,
            "cohesion_weight": 0.0,
            "force_ratio_weight": 0.6,
            "transition_cooldown_s": 0.0,
        },
        **(calibration_overrides or {}),
    }

    blue_pos = blue_position or [2_000.0, 10_000.0, 0.0]
    red_pos = red_position or [2_500.0, 10_000.0, 0.0]
    for side in payload["sides"]:
        side["commander_profile"] = ""
        side["doctrine_template"] = ""
        side["depots"] = []

    payload["sides"][0]["morale_initial"] = "STEADY"
    payload["sides"][0]["units"] = [
        {"unit_type": blue_unit_type, "count": blue_count, "position": blue_pos},
    ]
    payload["sides"][1]["morale_initial"] = red_morale_initial
    payload["sides"][1]["units"] = [
        {"unit_type": red_unit_type, "count": red_count, "position": red_pos},
    ]

    if with_logistics:
        blue_initial = [
            _item("CLASS_I", "ration_mre", blue_rations),
            _item("CLASS_I", "water_potable", blue_water),
        ]
        blue_max = [
            _item("CLASS_I", "ration_mre", max(blue_rations, 100.0)),
            _item("CLASS_I", "water_potable", max(blue_water, 200.0)),
        ]
        red_initial = [
            _item("CLASS_I", "ration_mre", 50.0),
            _item("CLASS_I", "water_potable", 100.0),
        ]
        routes: list[dict[str, Any]] = []
        if with_depot:
            payload["sides"][0]["depots"] = [
                {
                    "depot_id": "blue_dcp_depot",
                    "position": [500.0, 10_000.0],
                    "depot_type": "DEPOT",
                    "condition": 1.0,
                    "capacity_tons": 500.0,
                    "throughput_tons_per_hour": 100.0,
                    "initial_inventory": [
                        _item("CLASS_I", "ration_mre", 5000.0),
                        _item("CLASS_I", "water_potable", 5000.0),
                    ],
                },
            ]
            routes = [
                {
                    "route_id": "blue_class_i_route",
                    "side": "blue",
                    "depot_id": "blue_dcp_depot",
                    "unit_types": [blue_unit_type],
                    "transport_mode": "ROAD",
                    "transport_speed_kph": 40.0,
                    "capacity_tons_per_hour": 100.0,
                    "condition": route_condition,
                },
            ]
        payload["logistics"] = {
            "enabled": True,
            "update_interval_seconds": update_interval_seconds,
            "unit_profiles": [
                {
                    "side": "blue",
                    "unit_type": blue_unit_type,
                    "initial_inventory": blue_initial,
                    "maximum_inventory": blue_max,
                    "idle_consumption_per_hour": [],
                },
                {
                    "side": "red",
                    "unit_type": red_unit_type,
                    "initial_inventory": red_initial,
                    "maximum_inventory": red_initial,
                    "idle_consumption_per_hour": [],
                },
            ],
            "route_templates": routes,
        }
    else:
        payload["logistics"] = {"enabled": False}
    return payload


def _build_session(
    payload: dict[str, Any],
    *,
    seed: int = 120,
    max_ticks: int = 30,
    engagement_range_m: float = 10_000.0,
    morale_check_interval: int = 1,
    enable_supply_network: bool = True,
) -> RuntimeSession:
    config = CampaignScenarioConfig.model_validate(payload)
    prepared = SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id="rem033_test"),),
        source_label="rem033-surrender-pow-test",
    )
    return prepared.build(
        "rem033_test",
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        engine_config=EngineConfig(
            max_ticks=max_ticks,
            resolution_closing_range_mult=0.0,
        ),
        campaign_config=CampaignConfig(
            engagement_detection_range_m=engagement_range_m,
            enable_strategic_movement=False,
            enable_maintenance=False,
            enable_supply_network=enable_supply_network,
        ),
        battle_config=BattleConfig(
            engagement_range_m=engagement_range_m,
            morale_check_interval=morale_check_interval,
        ),
        strict_mode=True,
    )


def _step_until_surrender(session: RuntimeSession, *, max_steps: int = 12) -> None:
    for _ in range(max_steps):
        if session.context.prisoner_engine.surrender_records:
            return
        if session.step():
            return


def test_production_surrender_commits_morale_status_captor_and_pow_lifecycle() -> None:
    """Routed unit near active enemy surrenders via one atomic transaction into POW lifecycle.

    Compares against a matched no-surrender control to prove observable Class I
    consumption, guard strength deduction, and combat readiness deltas.
    """
    session = _build_session(
        _surrender_scenario_payload(
            blue_position=[2_000.0, 10_000.0, 0.0],
            red_position=[2_500.0, 10_000.0, 0.0],
            with_logistics=True,
            with_depot=False,
        ),
        seed=120,
        max_ticks=20,
    )
    # Matched control where red never degrades/surrenders
    control = _build_session(
        _surrender_scenario_payload(
            blue_position=[2_000.0, 10_000.0, 0.0],
            red_position=[2_500.0, 10_000.0, 0.0],
            red_morale_initial="STEADY",
            with_logistics=True,
            with_depot=False,
            calibration_overrides={
                "morale": {
                    "base_degrade_rate": 0.0,
                    "base_recover_rate": 0.0,
                    "casualty_weight": 0.0,
                    "suppression_weight": 0.0,
                    "leadership_weight": 0.0,
                    "cohesion_weight": 0.0,
                    "force_ratio_weight": 0.0,
                    "transition_cooldown_s": 0.0,
                },
            },
        ),
        seed=120,
        max_ticks=20,
    )

    ctx = session.context
    assert ctx.prisoner_engine is not None
    assert ctx.prisoner_engine.runtime_owned is True
    assert ctx.prisoner_engine.rng is ctx.rng_manager.get_stream(ModuleId.LOGISTICS)

    ration_before = ctx.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "ration_mre",
    )
    water_before = ctx.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "water_potable",
    )

    session.recorder.start()
    control.recorder.start()
    try:
        for _ in range(8):
            session.step()
            control.step()
    finally:
        session.recorder.stop()
        control.recorder.stop()

    surrendered_ids = sorted(ctx.prisoner_engine.surrender_records)
    assert len(surrendered_ids) >= 1
    for uid in surrendered_ids:
        unit = next(u for u in ctx.units_by_side["red"] if u.entity_id == uid)
        assert ctx.morale_states[uid] is MoraleState.SURRENDERED
        assert unit.status is UnitStatus.SURRENDERED
        rec = ctx.prisoner_engine.surrender_records[uid]
        assert rec.capturing_unit_id == BLUE_CAPTOR_ID
        assert rec.capturing_side == "blue"
        assert rec.personnel_surrendered + rec.personnel_escaped == rec.living_personnel_count
        assert rec.living_personnel_count == len(unit.personnel)

    # Ordered events published with authoritative timestamps (never datetime.min)
    surrender_events = session.recorder.events_of_type("SurrenderEvent")
    capture_events = session.recorder.events_of_type("PrisonerCapturedEvent")
    assert len(surrender_events) == len(surrendered_ids)
    assert len(capture_events) >= 1
    for ev in surrender_events + capture_events:
        assert ev.timestamp.year == 2024
        assert ev.data["capturing_unit_id"] == BLUE_CAPTOR_ID
        assert ev.data["capturing_side"] == "blue"

    # Verify strict per-surrender event ordering in recorder stream
    for uid in surrendered_ids:
        uid_events = [
            e.event_type
            for e in session.recorder.events
            if (
                (e.event_type == "MoraleStateChangeEvent" and e.data["unit_id"] == uid and e.data["new_state"] == int(MoraleState.SURRENDERED))
                or (e.event_type == "SurrenderEvent" and e.data["unit_id"] == uid)
                or (e.event_type == "PrisonerCapturedEvent" and e.data["surrendering_unit_id"] == uid)
            )
        ]
        assert uid_events[:2] == ["MoraleStateChangeEvent", "SurrenderEvent"]
        if ctx.prisoner_engine.surrender_records[uid].personnel_surrendered > 0:
            assert uid_events == [
                "MoraleStateChangeEvent",
                "SurrenderEvent",
                "PrisonerCapturedEvent",
            ]

    # Observable Class I outcome delta vs matched control
    ration_after = ctx.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "ration_mre",
    )
    water_after = ctx.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "water_potable",
    )
    ctrl_ration = control.context.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "ration_mre",
    )
    ctrl_water = control.context.stockpile_manager.get_unit_inventory(BLUE_CAPTOR_ID).available(
        CLASS_I, "water_potable",
    )
    assert ration_after < ration_before
    assert water_after < water_before
    assert ration_after < ctrl_ration
    assert water_after < ctrl_water

    # Observable guard strength & combat readiness delta vs matched control
    captor = ctx.units_by_side["blue"][0]
    ctrl_captor = control.context.units_by_side["blue"][0]
    assert ctx.prisoner_engine.guards_required_for_unit(BLUE_CAPTOR_ID) >= 1
    assert ctx.prisoner_engine.available_combat_personnel(captor) < len(captor.personnel)
    assert ctx.prisoner_engine.guard_readiness_factor(captor) < 1.0
    calc = CombatPowerCalculator()
    assert calc.assess(captor).readiness < calc.assess(ctrl_captor).readiness
    assert calc.assess(captor).effective_power < calc.assess(ctrl_captor).effective_power


def test_no_captor_in_range_blocks_surrender_and_fabricates_no_pows() -> None:
    """Active battle beyond capture radius blocks surrender and draws zero LOGISTICS RNG."""
    session = _build_session(
        _surrender_scenario_payload(
            blue_position=[2_000.0, 10_000.0, 0.0],
            red_position=[7_500.0, 10_000.0, 0.0],
            red_morale_initial="BROKEN",
            with_logistics=True,
            with_depot=False,
        ),
        seed=120,
        max_ticks=12,
        engagement_range_m=10_000.0,
    )
    ctx = session.context
    assert ctx.prisoner_engine is not None
    log_rng_before = copy.deepcopy(
        ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state,
    )

    session.recorder.start()
    try:
        for _ in range(8):
            session.step()
    finally:
        session.recorder.stop()

    # Battle genuinely ran and routed red units, but 5500m > 2000m blocked surrender
    morale_changes = session.recorder.events_of_type("MoraleStateChangeEvent")
    assert any(
        e.data["new_state"] == int(MoraleState.ROUTED)
        for e in morale_changes
    )
    for red_unit in ctx.units_by_side["red"]:
        assert ctx.morale_states[red_unit.entity_id] is not MoraleState.SURRENDERED
        assert red_unit.status is not UnitStatus.SURRENDERED
    assert ctx.prisoner_engine.total_prisoners() == 0
    assert ctx.prisoner_engine.surrender_records == {}
    assert session.recorder.events_of_type("SurrenderEvent") == []
    assert session.recorder.events_of_type("PrisonerCapturedEvent") == []
    # Zero LOGISTICS RNG perturbation because no surrender or POW existed
    assert (
        ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state
        == log_rng_before
    )


def test_reachable_depot_auto_evacuates_pows_while_severed_route_blocks_evacuation() -> None:
    """Intact depot route evacuates POWs after 12h held and frees guards; severed route blocks."""
    intact = _build_session(
        _surrender_scenario_payload(
            with_logistics=True,
            with_depot=True,
            route_condition=1.0,
            blue_rations=50.0,
            blue_water=100.0,
        ),
        seed=120,
        max_ticks=30,
    )
    severed = _build_session(
        _surrender_scenario_payload(
            with_logistics=True,
            with_depot=True,
            route_condition=0.0,
            blue_rations=50.0,
            blue_water=100.0,
        ),
        seed=120,
        max_ticks=30,
    )

    intact.recorder.start()
    severed.recorder.start()
    try:
        for _ in range(22):
            intact.step()
            severed.step()
    finally:
        intact.recorder.stop()
        severed.recorder.stop()

    intact_pow = intact.context.prisoner_engine
    severed_pow = severed.context.prisoner_engine
    assert len(intact_pow.groups) >= 1
    assert len(severed_pow.groups) >= 1

    # Intact route: groups reached EVACUATED at depot:blue_dcp_depot and freed tactical guards
    assert all(
        g.status == PrisonerStatus.EVACUATED
        and g.evacuation_destination_id == "depot:blue_dcp_depot"
        for g in intact_pow.groups.values()
    )
    assert intact_pow.total_prisoners() == 0
    assert intact_pow.total_evacuated_prisoners() > 0
    assert intact_pow.guards_required() == 0
    assert intact_pow.guard_readiness_factor(intact.context.units_by_side["blue"][0]) == 1.0
    evac_events = intact.recorder.events_of_type("PrisonerTransferredEvent")
    assert len(evac_events) == len(intact_pow.groups)
    assert all(e.data["destination_id"] == "depot:blue_dcp_depot" for e in evac_events)
    assert all(e.data["transfer_kind"] == "evacuation" for e in evac_events)
    # Depot delivered real Class I replenishment for POW draw
    depot_after = intact.context.stockpile_manager.get_depot("blue_dcp_depot").inventory.available(
        CLASS_I, "water_potable",
    )
    assert depot_after < 5000.0

    # Severed route: NO evacuation occurred, tactical captor remains encumbered
    assert all(g.status == PrisonerStatus.HELD for g in severed_pow.groups.values())
    assert severed_pow.total_prisoners() > 0
    assert severed_pow.guards_required_for_unit(BLUE_CAPTOR_ID) >= 1
    assert severed.recorder.events_of_type("PrisonerTransferredEvent") == []


def test_unguarded_and_ration_starved_pows_escape_deterministically_on_logistics_rng() -> None:
    """Loss of captor guards + Class I shortage drives deterministic escapes on LOGISTICS RNG."""
    session = _build_session(
        _surrender_scenario_payload(
            with_logistics=True,
            with_depot=False,
            blue_rations=0.5,
            blue_water=0.5,
        ),
        seed=120,
        max_ticks=30,
    )
    ctx = session.context
    session.recorder.start()
    try:
        _step_until_surrender(session)
        assert ctx.prisoner_engine.total_prisoners() > 0
        # Captor side loses guard control while also running out of rations
        for blue_unit in ctx.units_by_side["blue"]:
            blue_unit.status = UnitStatus.DESTROYED
        # Step until any active battle terminates cleanly before snapshotting MORALE/COMBAT RNG
        for _ in range(4):
            if not session.engine.battle_manager.active_battles:
                break
            session.step()
        assert not session.engine.battle_manager.active_battles

        morale_rng_before = copy.deepcopy(
            ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state,
        )
        combat_rng_before = copy.deepcopy(
            ctx.rng_manager.get_stream(ModuleId.COMBAT).bit_generator.state,
        )
        for _ in range(18):
            session.step()
    finally:
        session.recorder.stop()

    shortfalls = session.recorder.events_of_type("PrisonerSupplyShortfallEvent")
    escapes = session.recorder.events_of_type("PrisonerEscapedEvent")
    assert len(shortfalls) >= 1
    assert len(escapes) >= 1
    # Conservation across every group
    for g in ctx.prisoner_engine.groups.values():
        assert g.count + g.escaped_in_custody + g.released_count == g.initial_count
        assert len(g.held_member_ids) == g.count
        assert len(g.escaped_member_ids) == g.escaped_in_custody
    # Escape ticks after battle ended touched neither MORALE nor COMBAT streams
    assert ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state == morale_rng_before
    assert ctx.rng_manager.get_stream(ModuleId.COMBAT).bit_generator.state == combat_rng_before


def test_custody_transfer_and_release_lifecycle_in_production_runtime() -> None:
    """Transferring custody shifts guard & Class I burden; release clears burden and emits event."""
    session = _build_session(
        _surrender_scenario_payload(
            with_logistics=True,
            with_depot=False,
        ),
        seed=120,
        max_ticks=20,
    )
    ctx = session.context
    blue0, blue1 = ctx.units_by_side["blue"][0], ctx.units_by_side["blue"][1]
    session.recorder.start()
    try:
        _step_until_surrender(session)
        gid = sorted(ctx.prisoner_engine.groups)[0]
        orig_holder = ctx.prisoner_engine.get_group(gid).current_holder_unit_id
        other_blue = blue1 if orig_holder == blue0.entity_id else blue0

        other_water_before = ctx.stockpile_manager.get_unit_inventory(other_blue.entity_id).available(
            CLASS_I, "water_potable",
        )
        ctx.prisoner_engine.transfer_custody(
            gid,
            other_blue,
            timestamp=ctx.clock.current_time,
        )
        assert ctx.prisoner_engine.get_group(gid).current_holder_unit_id == other_blue.entity_id

        # Step 2 hours: new holder now bears Class I consumption
        session.step()
        session.step()
        other_water_after = ctx.stockpile_manager.get_unit_inventory(other_blue.entity_id).available(
            CLASS_I, "water_potable",
        )
        assert other_water_after < other_water_before

        # Release frees all remaining prisoners in the group
        expected_remaining = ctx.prisoner_engine.get_group(gid).count
        released = ctx.prisoner_engine.release(
            gid,
            reason="humanitarian_release",
            timestamp=ctx.clock.current_time,
        )
        assert released == expected_remaining
        assert ctx.prisoner_engine.get_group(gid).status == PrisonerStatus.RELEASED
        assert ctx.prisoner_engine.get_group(gid).count == 0
    finally:
        session.recorder.stop()

    transfers = session.recorder.events_of_type("PrisonerTransferredEvent")
    releases = session.recorder.events_of_type("PrisonerReleasedEvent")
    assert any(e.data["transfer_kind"] == "custody_transfer" for e in transfers)
    assert len(releases) == 1
    assert releases[0].data["reason"] == "humanitarian_release"


def test_production_duplicate_inactive_and_commit_failure_rollback_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live runtime rejects duplicate/inactive surrenders and rolls back commit failures atomically."""
    session = _build_session(
        _surrender_scenario_payload(with_logistics=True, with_depot=False),
        seed=120,
        max_ticks=15,
    )
    ctx = session.context
    _step_until_surrender(session)
    surr_uid = sorted(ctx.prisoner_engine.surrender_records)[0]
    surr_unit = next(u for u in ctx.units_by_side["red"] if u.entity_id == surr_uid)
    captor = ctx.units_by_side["blue"][0]

    # Duplicate surrender rejected with exact RNG preservation
    log_before = copy.deepcopy(ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state)
    morale_before = copy.deepcopy(ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state)
    with pytest.raises(ValueError, match="Duplicate surrender"):
        ctx.prisoner_engine.execute_surrender(
            morale_runtime=ctx.morale_runtime,
            surrendering_unit=surr_unit,
            capturing_unit=captor,
            timestamp=ctx.clock.current_time,
            current_time_s=ctx.clock.elapsed.total_seconds(),
        )
    assert ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state == log_before
    assert ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state == morale_before

    # Subscriber failure during battle surrender latches strict SimulationEngine closed
    session_fail = _build_session(
        _surrender_scenario_payload(with_logistics=True, with_depot=False),
        seed=120,
        max_ticks=15,
    )

    def _boom(_ev: SurrenderEvent) -> None:
        raise RuntimeError("downstream subscriber boom")

    session_fail.context.event_bus.subscribe(SurrenderEvent, _boom)
    with pytest.raises(ExceptionGroup, match="surrender transaction subscriber failures"):
        for _ in range(8):
            session_fail.step()
    with pytest.raises(ExceptionGroup, match="surrender transaction subscriber failures"):
        session_fail.step()

    # Pre-notification commit failure rolls back MoraleRuntime, PrisonerEngine, and BOTH RNGs
    session_rb = _build_session(
        _surrender_scenario_payload(with_logistics=True, with_depot=False),
        seed=120,
        max_ticks=15,
    )
    rb_ctx = session_rb.context
    # Advance until any red unit is ROUTED (before surrender)
    routed_red = None
    for _ in range(10):
        for candidate in rb_ctx.units_by_side["red"]:
            if rb_ctx.morale_states[candidate.entity_id] is MoraleState.ROUTED:
                routed_red = candidate
                break
        if routed_red is not None:
            break
        session_rb.step()
    assert routed_red is not None
    red0 = routed_red
    blue0 = rb_ctx.units_by_side["blue"][0]
    m_before = copy.deepcopy(rb_ctx.morale_runtime.get_state())
    p_before = copy.deepcopy(rb_ctx.prisoner_engine.get_state())
    m_rng_before = copy.deepcopy(rb_ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state)
    l_rng_before = copy.deepcopy(rb_ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state)
    captured_events: list[Event] = []
    rb_ctx.event_bus.subscribe(Event, captured_events.append)

    monkeypatch.setattr(
        rb_ctx.prisoner_engine,
        "_commit_surrender_intake",
        lambda _plan: (_ for _ in ()).throw(RuntimeError("injected commit error")),
    )
    with pytest.raises(RuntimeError, match="injected commit error"):
        rb_ctx.prisoner_engine.execute_surrender(
            morale_runtime=rb_ctx.morale_runtime,
            surrendering_unit=red0,
            capturing_unit=blue0,
            timestamp=rb_ctx.clock.current_time,
            current_time_s=rb_ctx.clock.elapsed.total_seconds(),
        )
    assert rb_ctx.morale_runtime.get_state() == m_before
    assert rb_ctx.prisoner_engine.get_state() == p_before
    assert red0.status is UnitStatus.ROUTING
    assert rb_ctx.rng_manager.get_stream(ModuleId.MORALE).bit_generator.state == m_rng_before
    assert rb_ctx.rng_manager.get_stream(ModuleId.LOGISTICS).bit_generator.state == l_rng_before
    assert captured_events == []


def test_recorder_and_fastapi_endpoints_expose_surrender_and_pow_lifecycle(
    tmp_path: Path,
) -> None:
    """FastAPI run summary, forces, events, and narrative endpoints expose surrender & POWs."""
    import asyncio
    import json
    import threading

    import yaml
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.database import Database
    from api.dependencies import get_db
    from api.routers.runs import router as runs_router
    from api.run_manager import RunManager

    scenario_file = tmp_path / "surrender_api_scenario.yaml"
    payload = _surrender_scenario_payload(
        duration_hours=8.0,
        tick_duration_seconds=600.0,
        update_interval_seconds=600.0,
        with_logistics=True,
        with_depot=False,
    )
    scenario_file.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")

    db_path = tmp_path / "surrender_api.db"
    db = Database(db_path)

    async def _run_and_store() -> str:
        await db.initialize()
        mgr = RunManager(db, data_dir=str(DATA_DIR))
        prepared = SimulationRuntimeFactory().prepare(
            scenario_file,
            DATA_DIR,
            (AnalysisVariant(variant_id="api-run"),),
        )
        result_bundle = mgr._run_sync(
            "run-pow-120",
            str(scenario_file),
            120,
            48,
            prepared,
            asyncio.get_running_loop(),
            None,
            None,
            threading.Event(),
        )
        await db.create_run(
            "run-pow-120",
            result_bundle["summary"]["scenario"],
            str(scenario_file),
            seed=120,
            max_ticks=48,
        )
        await db.update_run_status(
            "run-pow-120",
            "completed",
            result_json=json.dumps(result_bundle["summary"], default=str),
            events_json=json.dumps(result_bundle["events"], default=str),
        )
        return "run-pow-120"

    run_id = asyncio.run(_run_and_store())

    app = FastAPI()
    app.include_router(runs_router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            detail_resp = client.get(f"/api/runs/{run_id}")
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            summary = detail["result"]
            assert "prisoners" in summary
            assert summary["prisoners"]["total_surrendered_units"] >= 1
            assert summary["prisoners"]["surrendered_units_by_side"]["red"] >= 1
            assert summary["prisoners"]["total_captured"] > 0
            assert summary["prisoners"]["cumulative_ration_consumed"] > 0.0
            assert summary["prisoners"]["cumulative_water_consumed"] > 0.0
            assert len(summary["prisoners"]["surrender_records"]) >= 1
            assert len(summary["prisoners"]["groups"]) >= 1

            forces_resp = client.get(f"/api/runs/{run_id}/forces")
            assert forces_resp.status_code == 200
            red_forces = forces_resp.json()["sides"]["red"]
            assert red_forces["active"] < red_forces["total"]

            surr_resp = client.get(
                f"/api/runs/{run_id}/events",
                params={"event_type": "SurrenderEvent"},
            )
            assert surr_resp.status_code == 200
            surr_events = surr_resp.json()["events"]
            assert len(surr_events) >= 1
            assert surr_events[0]["data"]["capturing_unit_id"] == BLUE_CAPTOR_ID
            assert surr_events[0]["data"]["capturing_side"] == "blue"
            assert surr_events[0]["timestamp"] is not None

            pow_resp = client.get(
                f"/api/runs/{run_id}/events",
                params={"event_type": "PrisonerCapturedEvent", "side": "blue"},
            )
            assert pow_resp.status_code == 200
            pow_events = pow_resp.json()["events"]
            assert len(pow_events) >= 1
            assert pow_events[0]["data"]["prisoner_count"] > 0

            narr_resp = client.get(f"/api/runs/{run_id}/narrative")
            assert narr_resp.status_code == 200
            assert "SURRENDERS" in narr_resp.json()["narrative"]
    finally:
        asyncio.run(db.close())
