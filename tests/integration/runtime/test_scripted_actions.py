"""Production-path behavioral tests for Phase 132 / REM-045 typed scripted actions."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from api.run_manager import RunManager
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.personnel import InjuryState, PersonnelManager
from stochastic_warfare.movement.events import UnitMovedEvent
from stochastic_warfare.simulation.campaign import (
    CampaignConfig,
    ScriptedActionDisposition,
)
from stochastic_warfare.simulation.engine import RuntimeExecutionMode
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    ScenarioReferenceError,
)
from stochastic_warfare.tools.serializers import serialize_to_dict

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
FALLUJAH_SCENARIO = DATA_DIR / "scenarios/fallujah_phase_line_fran/scenario.yaml"


def _base_config_dict(
    *,
    blue_pos: tuple[float, float] = (1000.0, 5000.0),
    red_pos: tuple[float, float] = (9000.0, 5000.0),
    blue_unit_type: str = "m1a2",
    red_unit_type: str = "m1a2",
    tick_s: float = 10.0,
    duration_hours: float = 1.0,
    width_m: float = 10000.0,
    height_m: float = 10000.0,
    initial_ieds: list[dict[str, Any]] | None = None,
    scripted_events: list[dict[str, Any]] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
    victory_conditions: list[dict[str, Any]] | None = None,
    reinforcements: list[dict[str, Any]] | None = None,
    escalation_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    base = yaml.safe_load(
        (DATA_DIR / "scenarios/test_scenario/scenario.yaml").read_text(encoding="utf-8"),
    )
    payload: dict[str, Any] = {
        "name": "Phase 132 Scripted Action Production Control",
        "date": base["date"],
        "duration_hours": duration_hours,
        "tick_duration_seconds": tick_s,
        "terrain": base["terrain"] | {"width_m": width_m, "height_m": height_m},
        "sides": [
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": blue_unit_type,
                        "count": 1,
                        "position": [blue_pos[0], blue_pos[1]],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": red_unit_type,
                        "count": 1,
                        "position": [red_pos[0], red_pos[1]],
                    },
                ],
            },
        ],
        "initial_ieds": initial_ieds or [],
        "scripted_events": scripted_events or [],
    }
    if calibration_overrides:
        payload["calibration_overrides"] = calibration_overrides
    if victory_conditions:
        payload["victory_conditions"] = victory_conditions
    if reinforcements:
        payload["reinforcements"] = reinforcements
    if escalation_config is not None:
        payload["escalation_config"] = escalation_config
    return payload


def _prepare(raw: dict[str, Any], variant_id: str = "scripted") -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate(raw)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=variant_id),),
    )


def _build(
    prepared: PreparedScenario,
    *,
    variant_id: str = "scripted",
    seed: int = 42,
    max_ticks: int = 10,
    enable_strategic_movement: bool = False,
    execution_mode: RuntimeExecutionMode = RuntimeExecutionMode.STRICT,
) -> RuntimeSession:
    session = prepared.build(
        variant_id,
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        execution_mode=execution_mode,
        campaign_config=CampaignConfig(
            enable_strategic_movement=enable_strategic_movement,
        ),
    )
    assert session.recorder is not None
    session.recorder.start()
    return session


# ---------------------------------------------------------------------------
# 1. Loader preflight fail-closed controls (before runtime publication)
# ---------------------------------------------------------------------------


class TestScriptedActionPreflightFailClosed:
    """Missing owners, unknown targets/obstacles, wrong kinds, and OOB reject before build."""

    def test_hbied_without_unconventional_owner_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                scripted_events=[
                    {
                        "action_id": "missing_uw",
                        "time_s": 10.0,
                        "event_type": "hbied_detonation",
                        "obstacle_id": "ied_1",
                        "target_unit_id": "blue_m1a2_0000",
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="UnconventionalWarfareEngine"):
            _build(prepared)

    def test_hbied_unknown_obstacle_id_with_owner_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                escalation_config={},
                scripted_events=[
                    {
                        "action_id": "unknown_obs",
                        "time_s": 10.0,
                        "event_type": "hbied_detonation",
                        "obstacle_id": "ied_999",
                        "target_unit_id": "blue_m1a2_0000",
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="unknown obstacle_id"):
            _build(prepared)

    def test_hbied_wrong_obstacle_subtype_by_id_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                initial_ieds=[
                    {
                        "position": [2000.0, 5000.0],
                        "subtype": "command_wire",
                        "blast_radius_m": 15.0,
                        "concealment": 0.7,
                        "emplaced_by": "red_cell",
                    },
                ],
                scripted_events=[
                    {
                        "action_id": "wrong_subtype",
                        "time_s": 10.0,
                        "event_type": "hbied_detonation",
                        "obstacle_id": "ied_1",
                        "target_unit_id": "blue_m1a2_0000",
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="expected 'hbied'"):
            _build(prepared)

    def test_hbied_aliased_index_and_id_duplicate_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                initial_ieds=[
                    {
                        "position": [2000.0, 5000.0],
                        "subtype": "hbied",
                        "blast_radius_m": 20.0,
                        "concealment": 0.9,
                        "emplaced_by": "red_cell",
                    },
                ],
                scripted_events=[
                    {
                        "action_id": "first_by_index",
                        "time_s": 10.0,
                        "event_type": "hbied_detonation",
                        "obstacle_index": 0,
                        "target_unit_id": "blue_m1a2_0000",
                    },
                    {
                        "action_id": "second_by_id",
                        "time_s": 20.0,
                        "event_type": "hbied_detonation",
                        "obstacle_id": "ied_1",
                        "target_unit_id": "blue_m1a2_0000",
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="Duplicate hbied_detonation"):
            _build(prepared)

    def test_wp_without_incendiary_owner_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                scripted_events=[
                    {
                        "action_id": "missing_inc",
                        "time_s": 10.0,
                        "event_type": "wp_fire_zone",
                        "center": [5000.0, 5000.0],
                        "radius_m": 50.0,
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="IncendiaryDamageEngine"):
            _build(prepared)

    @pytest.mark.parametrize(
        ("action", "extra"),
        [
            (
                {
                    "action_id": "unknown_teleport_unit",
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "unit_id": "ghost_unit_9999",
                    "position": [2000.0, 5000.0],
                },
                {},
            ),
            (
                {
                    "action_id": "unknown_casualty_unit",
                    "time_s": 10.0,
                    "event_type": "casualty_pulse",
                    "unit_id": "ghost_unit_9999",
                    "casualties": 1,
                },
                {},
            ),
            (
                {
                    "action_id": "unknown_hbied_unit",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "obstacle_index": 0,
                    "target_unit_id": "ghost_unit_9999",
                },
                {
                    "initial_ieds": [
                        {
                            "position": [2000.0, 5000.0],
                            "subtype": "hbied",
                            "blast_radius_m": 20.0,
                            "concealment": 0.85,
                            "emplaced_by": "red_cell",
                        },
                    ],
                },
            ),
        ],
    )
    def test_unknown_target_unit_fails_closed(
        self,
        action: dict[str, Any],
        extra: dict[str, Any],
    ) -> None:
        prepared = _prepare(_base_config_dict(scripted_events=[action], **extra))
        with pytest.raises(ScenarioReferenceError, match="unknown unit"):
            _build(prepared)

    @pytest.mark.parametrize(
        ("action", "extra"),
        [
            (
                {
                    "action_id": "oob_teleport",
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [25000.0, 5000.0],
                },
                {},
            ),
            (
                {
                    "action_id": "oob_wp",
                    "time_s": 10.0,
                    "event_type": "wp_fire_zone",
                    "center": [-10.0, 5000.0],
                    "radius_m": 50.0,
                },
                {"calibration_overrides": {"enable_fire_zones": True}},
            ),
        ],
    )
    def test_out_of_terrain_extent_fails_closed(
        self,
        action: dict[str, Any],
        extra: dict[str, Any],
    ) -> None:
        prepared = _prepare(_base_config_dict(scripted_events=[action], **extra))
        with pytest.raises(ScenarioReferenceError, match="outside terrain extent"):
            _build(prepared)

    def test_reinforcement_target_before_arrival_fails_closed(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                reinforcements=[
                    {
                        "side": "blue",
                        "arrival_time_s": 100.0,
                        "units": [{"unit_type": "m1a2", "count": 1}],
                        "position": [1500.0, 5000.0],
                    },
                ],
                scripted_events=[
                    {
                        "action_id": "early_reinf_move",
                        "time_s": 50.0,
                        "event_type": "unit_teleport",
                        "unit_id": "reinforce_blue_0000_m1a2_0000",
                        "position": [2000.0, 5000.0],
                    },
                ],
            ),
        )
        with pytest.raises(ScenarioReferenceError, match="arriving later"):
            _build(prepared)


# ---------------------------------------------------------------------------
# 2. All four action families: production-path controls + outcome deltas
# ---------------------------------------------------------------------------


class TestAllFourActionFamiliesProductionBehavior:
    """Each of the 4 families executes via SimulationRuntimeFactory with observable effects."""

    def test_hbied_detonation_production_control_and_failure_controls(self) -> None:
        ieds = [
            {
                "position": [2000.0, 5000.0],
                "subtype": "hbied",
                "blast_radius_m": 25.0,
                "concealment": 0.90,
                "emplaced_by": "aqi_cell",
            },
            {
                "position": [2400.0, 5000.0],
                "subtype": "hbied",
                "blast_radius_m": 22.0,
                "concealment": 0.88,
                "emplaced_by": "aqi_cell",
            },
        ]
        scheduled = _build(
            _prepare(
                _base_config_dict(
                    width_m=100000.0,
                    blue_pos=(1000.0, 5000.0),
                    red_pos=(99000.0, 5000.0),
                    initial_ieds=ieds,
                    scripted_events=[
                        {
                            "action_id": "hbied_by_index",
                            "time_s": 10.0,
                            "event_type": "hbied_detonation",
                            "obstacle_index": 0,
                            "target_unit_id": "blue_m1a2_0000",
                        },
                        {
                            "action_id": "hbied_by_id",
                            "time_s": 20.0,
                            "event_type": "hbied_detonation",
                            "obstacle_id": "ied_2",
                            "target_unit_id": "blue_m1a2_0000",
                        },
                    ],
                ),
            ),
            max_ticks=3,
        )
        control = _build(
            _prepare(
                _base_config_dict(
                    width_m=100000.0,
                    blue_pos=(1000.0, 5000.0),
                    red_pos=(99000.0, 5000.0),
                    initial_ieds=ieds,
                    scripted_events=[],
                ),
            ),
            max_ticks=3,
        )
        scheduled.run_to_completion()
        control.run_to_completion()

        assert scheduled.context.unconventional_engine is not None
        assert not scheduled.context.unconventional_engine.is_ied_active("ied_1")
        assert not scheduled.context.unconventional_engine.is_ied_active("ied_2")
        assert control.context.unconventional_engine is not None
        assert control.context.unconventional_engine.is_ied_active("ied_1")
        assert control.context.unconventional_engine.is_ied_active("ied_2")

        assert scheduled.recorder is not None and control.recorder is not None
        sched_ieds = scheduled.recorder.events_of_type("IEDDetonationEvent")
        assert [(e.data["obstacle_id"], e.data["target_unit_id"], e.data["blast_radius_m"]) for e in sched_ieds] == [
            ("ied_1", "blue_m1a2_0000", 25.0),
            ("ied_2", "blue_m1a2_0000", 22.0),
        ]
        assert control.recorder.events_of_type("IEDDetonationEvent") == []

        committed = scheduled.recorder.events_of_type("ScriptedActionCommittedEvent")
        assert len(committed) == 2
        assert committed[0].data["effect_receipt"]["obstacle_id"] == "ied_1"
        assert committed[1].data["effect_receipt"]["obstacle_id"] == "ied_2"

        # Already-detonated HBIED must fail explicitly and never mark completed.
        already_spent = _build(
            _prepare(
                _base_config_dict(
                    width_m=100000.0,
                    blue_pos=(1000.0, 5000.0),
                    red_pos=(99000.0, 5000.0),
                    initial_ieds=ieds[:1],
                    scripted_events=[
                        {
                            "action_id": "spent_hbied",
                            "time_s": 10.0,
                            "event_type": "hbied_detonation",
                            "obstacle_index": 0,
                            "target_unit_id": "blue_m1a2_0000",
                        },
                    ],
                ),
            ),
            max_ticks=2,
        )
        already_spent.context.unconventional_engine.detonate_ied("ied_1", "blue_m1a2_0000")
        with pytest.raises(RuntimeError, match="already inactive"):
            already_spent.step()
        rec = already_spent.engine.campaign_manager.scripted_action_record("spent_hbied")
        assert rec.disposition is ScriptedActionDisposition.FAILED
        assert rec.commit_time_s is None
        assert rec.effect_receipt is None
        assert already_spent.recorder is not None
        assert len(already_spent.recorder.events_of_type("ScriptedActionFailedEvent")) == 1
        assert len(already_spent.recorder.events_of_type("ScriptedActionCommittedEvent")) == 0

    def test_wp_fire_zone_burns_stationed_unit_vs_unscheduled_control(self) -> None:
        # Both runs use WEAPONS_HOLD + defensive red strongpoint so only the scripted
        # WP fire zone can inflict burn damage on the stationed defender.
        common_kwargs = dict(
            blue_pos=(4800.0, 5000.0),
            red_pos=(5000.0, 5000.0),
            tick_s=5.0,
            calibration_overrides={
                "enable_fire_zones": True,
                "fire_damage_per_tick": 0.40,
                "roe_level": "WEAPONS_HOLD",
                "defensive_sides": ["red"],
                "destruction_threshold": 0.5,
                "disable_threshold": 0.3,
            },
        )
        scheduled = _build(
            _prepare(
                _base_config_dict(
                    **common_kwargs,
                    scripted_events=[
                        {
                            "action_id": "wp_askari_prep",
                            "time_s": 5.0,
                            "event_type": "wp_fire_zone",
                            "center": [5000.0, 5000.0],
                            "radius_m": 80.0,
                            "fuel_load": 0.8,
                            "duration_s": 15.0,
                        },
                    ],
                ),
            ),
            max_ticks=6,
        )
        control = _build(
            _prepare(_base_config_dict(**common_kwargs, scripted_events=[])),
            max_ticks=6,
        )
        scheduled.run_to_completion()
        control.run_to_completion()

        assert scheduled.context.incendiary_engine is not None
        sched_red = scheduled.context.units_by_side["red"][0]
        ctrl_red = control.context.units_by_side["red"][0]
        assert sched_red.status in (UnitStatus.DISABLED, UnitStatus.DESTROYED)
        assert ctrl_red.status is UnitStatus.ACTIVE

        # Active fire zone fire_1 exists in scheduled run and covers the defender;
        # unscheduled control has no active fire zones.
        active_zones = scheduled.context.incendiary_engine.get_state()["active_zones"]
        assert any(z["zone_id"] == "fire_1" for z in active_zones)
        assert scheduled.context.incendiary_engine.position_in_active_fire(sched_red.position)
        assert control.context.incendiary_engine is None or not control.context.incendiary_engine.has_active_fire_zones

        rec = scheduled.engine.campaign_manager.scripted_action_record("wp_askari_prep")
        assert rec.disposition is ScriptedActionDisposition.COMMITTED
        assert rec.commit_time_s == 5.0
        assert rec.effect_receipt is not None
        assert rec.effect_receipt["zone_id"] == "fire_1"
        assert rec.effect_receipt["center"] == [5000.0, 5000.0, 0.0]

        assert scheduled.recorder is not None and control.recorder is not None
        assert len(scheduled.recorder.events_of_type("ScriptedActionCommittedEvent")) == 1
        assert len(control.recorder.events_of_type("ScriptedActionCommittedEvent")) == 0
        assert len(scheduled.recorder.events_of_type("UnitDestroyedEvent")) + len(
            scheduled.recorder.events_of_type("UnitDisabledEvent"),
        ) >= 1
        assert len(control.recorder.events_of_type("UnitDestroyedEvent")) == 0

    def test_unit_teleport_triggers_engagement_and_rolls_back_on_error(self) -> None:
        # Blue and red start 98 km apart (no engagement); scripted relocation puts blue in range.
        common_kwargs = dict(
            width_m=100000.0,
            height_m=10000.0,
            blue_pos=(1000.0, 5000.0),
            red_pos=(99000.0, 5000.0),
            tick_s=10.0,
        )
        scheduled = _build(
            _prepare(
                _base_config_dict(
                    **common_kwargs,
                    scripted_events=[
                        {
                            "action_id": "cav_jump_off",
                            "time_s": 10.0,
                            "event_type": "unit_teleport",
                            "unit_id": "blue_m1a2_0000",
                            "position": [97500.0, 5000.0],
                        },
                    ],
                ),
            ),
            max_ticks=5,
        )
        control = _build(
            _prepare(_base_config_dict(**common_kwargs, scripted_events=[])),
            max_ticks=5,
        )
        scheduled.run_to_completion()
        control.run_to_completion()

        assert scheduled.recorder is not None and control.recorder is not None
        moved = scheduled.recorder.events_of_type("UnitMovedEvent")
        assert len(moved) == 1
        assert moved[0].data["unit_id"] == "blue_m1a2_0000"
        assert moved[0].data["from_pos"][:2] == (1000.0, 5000.0)
        assert moved[0].data["to_pos"][:2] == (97500.0, 5000.0)
        assert moved[0].data["distance"] == pytest.approx(96500.0)
        assert control.recorder.events_of_type("UnitMovedEvent") == []

        # Relocation brought forces into contact and produced real combat engagements.
        assert len(scheduled.recorder.events_of_type("EngagementEvent")) >= 1
        assert len(control.recorder.events_of_type("EngagementEvent")) == 0

        # Rollback control: failing subscriber during UnitMovedEvent restores position & heading.
        rollback_sess = _build(
            _prepare(
                _base_config_dict(
                    **common_kwargs,
                    scripted_events=[
                        {
                            "action_id": "rollback_move",
                            "time_s": 10.0,
                            "event_type": "unit_teleport",
                            "unit_id": "blue_m1a2_0000",
                            "position": [50000.0, 5000.0],
                        },
                    ],
                ),
            ),
            max_ticks=2,
        )
        blue = rollback_sess.context.units_by_side["blue"][0]
        orig_pos = blue.position
        orig_heading = blue.heading

        def fail_move(_event: UnitMovedEvent) -> None:
            raise RuntimeError("move subscriber failure")

        rollback_sess.context.event_bus.subscribe(UnitMovedEvent, fail_move)
        with pytest.raises(RuntimeError, match="move subscriber failure"):
            rollback_sess.step()
        assert blue.position == orig_pos
        assert blue.heading == orig_heading
        rec = rollback_sess.engine.campaign_manager.scripted_action_record("rollback_move")
        assert rec.disposition is ScriptedActionDisposition.FAILED
        assert rollback_sess.recorder is not None
        assert len(rollback_sess.recorder.events_of_type("ScriptedActionFailedEvent")) == 1

        # Inactive/destroyed unit cannot be relocated.
        dead_sess = _build(
            _prepare(
                _base_config_dict(
                    **common_kwargs,
                    scripted_events=[
                        {
                            "action_id": "dead_move",
                            "time_s": 10.0,
                            "event_type": "unit_teleport",
                            "unit_id": "blue_m1a2_0000",
                            "position": [50000.0, 5000.0],
                        },
                    ],
                ),
            ),
            max_ticks=2,
        )
        dead_blue = dead_sess.context.units_by_side["blue"][0]
        dead_blue.status = UnitStatus.DESTROYED
        with pytest.raises(RuntimeError, match="cannot relocate"):
            dead_sess.step()
        assert dead_blue.position == orig_pos
        assert (
            dead_sess.engine.campaign_manager.scripted_action_record("dead_move").disposition
            is ScriptedActionDisposition.FAILED
        )

    def test_casualty_pulse_routes_through_personnel_status_morale_and_victory(self) -> None:
        # Sub-control A: light casualty pulse on a 13-man Marine squad stays ACTIVE,
        # preserves roster length (no .pop()), marks exact KIA, and invokes MoraleRuntime.
        light_sess = _build(
            _prepare(
                _base_config_dict(
                    width_m=100000.0,
                    blue_pos=(1000.0, 5000.0),
                    red_pos=(99000.0, 5000.0),
                    blue_unit_type="us_marine_rifle_squad_urban",
                    scripted_events=[
                        {
                            "action_id": "sniper_ambush",
                            "time_s": 10.0,
                            "event_type": "casualty_pulse",
                            "unit_id": "blue_us_marine_rifle_squad_urban_0000",
                            "casualties": 2,
                        },
                    ],
                ),
            ),
            max_ticks=2,
        )
        squad = light_sess.context.units_by_side["blue"][0]
        initial_roster_len = len(squad.personnel)
        assert initial_roster_len >= 9
        light_sess.step()

        assert len(squad.personnel) == initial_roster_len  # Never popped!
        assert PersonnelManager.effective_count(squad.personnel) == initial_roster_len - 2
        kia_members = [m.member_id for m in squad.personnel if m.injury is InjuryState.KIA]
        assert len(kia_members) == 2
        assert squad.status is UnitStatus.ACTIVE
        assert light_sess.context.morale_runtime is not None
        morale_rec = light_sess.context.morale_runtime.record_for(squad.entity_id)
        assert morale_rec.last_check_time_s == 10.0
        assert morale_rec.generation >= 1

        rec = light_sess.engine.campaign_manager.scripted_action_record("sniper_ambush")
        assert rec.disposition is ScriptedActionDisposition.COMMITTED
        assert rec.effect_receipt is not None
        assert rec.effect_receipt["affected_member_ids"] == list(reversed(kia_members))
        assert rec.effect_receipt["total_personnel"] == initial_roster_len
        assert rec.effect_receipt["effective_personnel_after"] == initial_roster_len - 2

        # Sub-control B: lethal casualty pulse destroys red unit and triggers force_destroyed victory.
        lethal_common = dict(
            width_m=100000.0,
            blue_pos=(1000.0, 5000.0),
            red_pos=(99000.0, 5000.0),
            victory_conditions=[
                {
                    "type": "force_destroyed",
                    "side": "blue",
                    "params": {"threshold": 0.5, "target_side": "red"},
                },
            ],
        )
        lethal_sched = _build(
            _prepare(
                _base_config_dict(
                    **lethal_common,
                    scripted_events=[
                        {
                            "action_id": "building_collapse",
                            "time_s": 10.0,
                            "event_type": "casualty_pulse",
                            "unit_id": "red_m1a2_0000",
                            "casualties": 3,
                        },
                    ],
                ),
            ),
            max_ticks=4,
        )
        lethal_ctrl = _build(
            _prepare(_base_config_dict(**lethal_common, scripted_events=[])),
            max_ticks=4,
        )
        sched_result = lethal_sched.run_to_completion()
        ctrl_result = lethal_ctrl.run_to_completion()

        assert sched_result.victory_result.condition_type == "force_destroyed"
        assert sched_result.victory_result.winning_side == "blue"
        assert ctrl_result.victory_result.condition_type == "max_ticks"

        red = lethal_sched.context.units_by_side["red"][0]
        assert red.status is UnitStatus.DESTROYED
        assert len(red.personnel) == 4
        assert PersonnelManager.effective_count(red.personnel) == 1
        assert lethal_sched.recorder is not None
        assert len(lethal_sched.recorder.events_of_type("PersonnelCasualtyEvent")) == 3
        assert len(lethal_sched.recorder.events_of_type("UnitDestroyedEvent")) == 1
        assert len(lethal_sched.recorder.events_of_type("DamageEvent")) == 1

        # Sub-control C: failure during morale check rolls back KIA injuries, status, and RNG.
        rb_sess = _build(
            _prepare(
                _base_config_dict(
                    width_m=100000.0,
                    blue_pos=(1000.0, 5000.0),
                    red_pos=(99000.0, 5000.0),
                    blue_unit_type="us_marine_rifle_squad_urban",
                    scripted_events=[
                        {
                            "action_id": "rb_casualty",
                            "time_s": 10.0,
                            "event_type": "casualty_pulse",
                            "unit_id": "blue_us_marine_rifle_squad_urban_0000",
                            "casualties": 2,
                        },
                    ],
                ),
            ),
            max_ticks=2,
        )
        rb_squad = rb_sess.context.units_by_side["blue"][0]
        rng_before = copy.deepcopy(rb_sess.context.morale_runtime.rng.bit_generator.state)
        orig_check_transition = rb_sess.context.morale_runtime.check_transition

        def fail_morale(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("morale transition failure")

        rb_sess.context.morale_runtime.check_transition = fail_morale  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="morale transition failure"):
            rb_sess.step()

        assert all(m.injury is InjuryState.HEALTHY for m in rb_squad.personnel)
        assert rb_squad.status is UnitStatus.ACTIVE
        assert rb_sess.context.morale_runtime.rng.bit_generator.state == rng_before
        assert rb_sess.recorder is not None
        assert rb_sess.recorder.events_of_type("PersonnelCasualtyEvent") == []
        assert rb_sess.recorder.events_of_type("DamageEvent") == []
        assert (
            rb_sess.engine.campaign_manager.scripted_action_record("rb_casualty").disposition
            is ScriptedActionDisposition.FAILED
        )

        # Restoring check_transition and retrying emits casualty/damage events exactly once.
        rb_sess.context.morale_runtime.check_transition = orig_check_transition  # type: ignore[method-assign]
        retried = rb_sess.engine.campaign_manager.retry_failed_scripted_actions(
            rb_sess.context,
            rb_sess.context.clock.elapsed.total_seconds(),
        )
        assert retried == 1
        assert PersonnelManager.effective_count(rb_squad.personnel) == len(rb_squad.personnel) - 2
        assert len(rb_sess.recorder.events_of_type("PersonnelCasualtyEvent")) == 2
        assert len(rb_sess.recorder.events_of_type("DamageEvent")) == 1
        retry_rec = rb_sess.engine.campaign_manager.scripted_action_record("rb_casualty")
        assert retry_rec.disposition is ScriptedActionDisposition.COMMITTED
        assert retry_rec.attempt_count == 2


# ---------------------------------------------------------------------------
# 3. Combined all-4-families replay, checkpointing, rollback/retry, and API/Fallujah
# ---------------------------------------------------------------------------


class TestCombinedAllFourFamiliesPersistenceAndExposure:
    """All 4 action families together: determinism, checkpoints, tamper rejection, retry, exposure."""

    def _combined_prepared(self) -> PreparedScenario:
        return _prepare(
            _base_config_dict(
                width_m=100000.0,
                height_m=10000.0,
                blue_pos=(1000.0, 5000.0),
                red_pos=(99000.0, 5000.0),
                tick_s=10.0,
                initial_ieds=[
                    {
                        "position": [2000.0, 5000.0],
                        "subtype": "hbied",
                        "blast_radius_m": 20.0,
                        "concealment": 0.90,
                        "emplaced_by": "cell_a",
                    },
                ],
                calibration_overrides={"enable_fire_zones": True},
                scripted_events=[
                    {
                        "action_id": "step_1_teleport",
                        "time_s": 10.0,
                        "event_type": "unit_teleport",
                        "unit_id": "blue_m1a2_0000",
                        "position": [2000.0, 5000.0],
                    },
                    {
                        "action_id": "step_2_hbied",
                        "time_s": 20.0,
                        "event_type": "hbied_detonation",
                        "obstacle_index": 0,
                        "target_unit_id": "blue_m1a2_0000",
                    },
                    {
                        "action_id": "step_3_wp",
                        "time_s": 30.0,
                        "event_type": "wp_fire_zone",
                        "center": [2200.0, 5000.0],
                        "radius_m": 60.0,
                        "fuel_load": 0.7,
                        "duration_s": 600.0,
                    },
                    {
                        "action_id": "step_4_casualties",
                        "time_s": 40.0,
                        "event_type": "casualty_pulse",
                        "unit_id": "blue_m1a2_0000",
                        "casualties": 2,
                    },
                ],
            ),
        )

    def test_all_four_families_deterministic_replay_checkpoint_and_api_exposure(self) -> None:
        prepared = self._combined_prepared()

        # Run two independent fresh sessions with same seed and assert exact equality.
        live = _build(prepared, seed=101, max_ticks=5)
        replay = _build(prepared, seed=101, max_ticks=5)
        checkpoints: list[bytes] = [live.engine.checkpoint()]
        for _ in range(5):
            assert not live.step()
            assert not replay.step()
            checkpoints.append(live.engine.checkpoint())
            assert checkpoints[-1] == replay.engine.checkpoint()

        assert live.recorder is not None and replay.recorder is not None
        assert live.recorder.events == replay.recorder.events

        # Verify all 4 families committed once and produced public lifecycle & domain events.
        committed_events = live.recorder.events_of_type("ScriptedActionCommittedEvent")
        assert [e.data["action_type"] for e in committed_events] == [
            "unit_teleport",
            "hbied_detonation",
            "wp_fire_zone",
            "casualty_pulse",
        ]
        assert len(live.recorder.events_of_type("ScriptedActionAttemptedEvent")) == 4
        assert len(live.recorder.events_of_type("ScriptedActionFailedEvent")) == 0
        assert len(live.recorder.events_of_type("UnitMovedEvent")) == 1
        assert len(live.recorder.events_of_type("IEDDetonationEvent")) == 1
        assert len(live.recorder.events_of_type("PersonnelCasualtyEvent")) == 2

        # Fresh restore from tick 0 (all pending), tick 2 (mixed), and tick 4 (all committed).
        for idx in (0, 2, 4):
            fresh = _build(prepared, seed=101, max_ticks=5)
            fresh.engine.restore(checkpoints[idx])
            assert fresh.engine.checkpoint() == checkpoints[idx]
            for step_idx in range(idx + 1, 6):
                assert not fresh.step()
                assert fresh.engine.checkpoint() == checkpoints[step_idx]
            assert fresh.recorder is not None
            assert fresh.recorder.events == live.recorder.events

        # In-place rewind on live session back to tick 1, then run forward to tick 5.
        live.engine.restore(checkpoints[1])
        assert live.engine.checkpoint() == checkpoints[1]
        for step_idx in range(2, 6):
            assert not live.step()
            assert live.engine.checkpoint() == checkpoints[step_idx]
        assert live.recorder.events == replay.recorder.events

        # Cross-owner receipt tamper rejection (all fail atomically with zero mutation).
        final_state = json.loads(checkpoints[-1])
        before_tamper = live.engine.checkpoint()

        # 1. Forged HBIED: obstacle still active while receipt says committed.
        bad_hbied = copy.deepcopy(final_state)
        bad_hbied["context"]["unconventional_engine"]["ieds"]["ied_1"]["active"] = True
        with pytest.raises(ValueError, match="hbied_detonation receipt"):
            live.engine.restore(json.dumps(bad_hbied).encode())
        assert live.engine.checkpoint() == before_tamper

        # 2. Forged WP fire zone: receipt zone_id absent from incendiary_engine.
        bad_wp = copy.deepcopy(final_state)
        bad_wp["campaign"]["scripted_events"]["actions"][2]["effect_receipt"]["zone_id"] = "fire_999"
        with pytest.raises(ValueError, match="wp_fire_zone receipt"):
            live.engine.restore(json.dumps(bad_wp).encode())
        assert live.engine.checkpoint() == before_tamper

        # 3. Forged casualty pulse: affected crew member not marked KIA in unit state.
        bad_cas = copy.deepcopy(final_state)
        affected_id = bad_cas["campaign"]["scripted_events"]["actions"][3]["effect_receipt"]["affected_member_ids"][0]
        for member in bad_cas["context"]["units_by_side"]["blue"][0]["personnel"]:
            if member["member_id"] == affected_id:
                member["injury"] = int(InjuryState.HEALTHY)
        with pytest.raises(ValueError, match="not recorded as KIA"):
            live.engine.restore(json.dumps(bad_cas).encode())
        assert live.engine.checkpoint() == before_tamper

        # Public API frame & event serialization exposure proof.
        frame = RunManager._capture_frame(
            live.context.clock.tick_count,
            live.context,
            morale_states=live.context.morale_states,
            unit_weapons=live.context.unit_weapons,
        )
        blue_frame = next(u for u in frame["units"] if u["id"] == "blue_m1a2_0000")
        assert (blue_frame["x"], blue_frame["y"]) == (2000.0, 5000.0)
        assert blue_frame["hp"] == 0.5  # 2 of 4 crew effective!
        assert blue_frame["s"] == int(UnitStatus.DESTROYED)
        serialized_events = [serialize_to_dict(e) for e in live.recorder.events]
        # Verify full JSON round-trip compatibility for API storage/streaming.
        decoded = json.loads(json.dumps(serialized_events))
        committed_api = [e for e in decoded if e["event_type"] == "ScriptedActionCommittedEvent"]
        assert len(committed_api) == 4
        assert {e["data"]["action_id"] for e in committed_api} == {
            "step_1_teleport",
            "step_2_hbied",
            "step_3_wp",
            "step_4_casualties",
        }

    def test_explicit_failure_and_retry_without_duplicate_effects(self) -> None:
        prepared = _prepare(
            _base_config_dict(
                width_m=100000.0,
                blue_pos=(1000.0, 5000.0),
                red_pos=(99000.0, 5000.0),
                calibration_overrides={"enable_fire_zones": True},
                scripted_events=[
                    {
                        "action_id": "retryable_wp",
                        "time_s": 10.0,
                        "event_type": "wp_fire_zone",
                        "center": [2000.0, 5000.0],
                        "radius_m": 60.0,
                        "fuel_load": 0.7,
                        "duration_s": 300.0,
                    },
                ],
            ),
        )
        sess = _build(prepared, max_ticks=3)
        ctx = sess.context
        mgr = sess.engine.campaign_manager
        saved_inc = ctx.incendiary_engine
        assert saved_inc is not None

        # Simulate transient missing owner at due time.
        ctx.incendiary_engine = None
        with pytest.raises(RuntimeError, match="IncendiaryDamageEngine"):
            mgr.check_scripted_events(ctx, 10.0)

        failed_rec = mgr.scripted_action_record("retryable_wp")
        assert failed_rec.disposition is ScriptedActionDisposition.FAILED
        assert failed_rec.attempt_count == 1
        assert failed_rec.commit_time_s is None
        assert failed_rec.effect_receipt is None
        assert failed_rec.failure_reason is not None
        assert mgr.get_state()["scripted_events"]["completed"] == []
        assert not saved_inc.has_active_fire_zones

        # Restore owner: ordinary check_scripted_events does not auto-retry FAILED actions.
        ctx.incendiary_engine = saved_inc
        assert mgr.check_scripted_events(ctx, 10.0) == 0
        assert not saved_inc.has_active_fire_zones

        # Explicit retry commits cleanly once with attempt_count == 2.
        assert mgr.retry_failed_scripted_actions(ctx, 10.0) == 1
        committed_rec = mgr.scripted_action_record("retryable_wp")
        assert committed_rec.disposition is ScriptedActionDisposition.COMMITTED
        assert committed_rec.attempt_count == 2
        assert committed_rec.commit_time_s == 10.0
        assert committed_rec.failure_reason is None
        assert committed_rec.effect_receipt is not None
        assert committed_rec.effect_receipt["zone_id"] == "fire_1"
        assert len(saved_inc.get_state()["active_zones"]) == 1

        # Calling retry or check again produces zero duplicate effects.
        assert mgr.retry_failed_scripted_actions(ctx, 20.0) == 0
        assert mgr.check_scripted_events(ctx, 20.0) == 0
        assert len(saved_inc.get_state()["active_zones"]) == 1

        # Verify full public event audit trail: 2 attempts, 1 failure, 1 commit.
        assert sess.recorder is not None
        assert len(sess.recorder.events_of_type("ScriptedActionAttemptedEvent")) == 2
        assert len(sess.recorder.events_of_type("ScriptedActionFailedEvent")) == 1
        assert len(sess.recorder.events_of_type("ScriptedActionCommittedEvent")) == 1

    def test_fallujah_phase_line_fran_typed_schedule_and_checkpoint_roundtrip(self) -> None:
        prepared = SimulationRuntimeFactory().prepare(
            FALLUJAH_SCENARIO,
            DATA_DIR,
            (AnalysisVariant(variant_id="fallujah-scripted"),),
        )
        sess = _build(prepared, variant_id="fallujah-scripted", seed=42, max_ticks=3)
        records = sess.engine.campaign_manager.scripted_action_records
        assert len(records) == 11
        assert [r.event_type for r in records] == [
            "unit_teleport",
            "unit_teleport",
            "unit_teleport",
            "hbied_detonation",
            "casualty_pulse",
            "casualty_pulse",
            "wp_fire_zone",
            "hbied_detonation",
            "wp_fire_zone",
            "hbied_detonation",
            "casualty_pulse",
        ]
        assert all(r.disposition is ScriptedActionDisposition.PENDING for r in records)

        cp0 = sess.engine.checkpoint()
        assert not sess.step()
        cp1 = sess.engine.checkpoint()

        fresh = _build(prepared, variant_id="fallujah-scripted", seed=42, max_ticks=3)
        fresh.engine.restore(cp0)
        assert fresh.engine.checkpoint() == cp0
        assert not fresh.step()
        assert fresh.engine.checkpoint() == cp1

    def test_evaluator_harness_exposes_all_four_scripted_action_families(
        self,
        tmp_path: Path,
    ) -> None:
        from scripts.evaluate_scenarios import run_scenario

        scenario_dir = tmp_path / "scripted_all_four_eval"
        scenario_dir.mkdir(parents=True)
        scenario_yaml = scenario_dir / "scenario.yaml"
        raw = self._combined_prepared().source_config.model_dump(mode="json")
        raw["duration_hours"] = 50.0 / 3600.0
        scenario_yaml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

        eval_result = run_scenario(scenario_yaml, DATA_DIR, seed=42)
        assert eval_result.success, eval_result.error
        assert eval_result.event_type_counts.get("ScriptedActionAttemptedEvent") == 4
        assert eval_result.event_type_counts.get("ScriptedActionCommittedEvent") == 4
        assert eval_result.event_type_counts.get("ScriptedActionFailedEvent", 0) == 0
        assert eval_result.event_type_counts.get("UnitMovedEvent") == 1
        assert eval_result.event_type_counts.get("IEDDetonationEvent") == 1
        assert eval_result.event_type_counts.get("PersonnelCasualtyEvent") == 2
