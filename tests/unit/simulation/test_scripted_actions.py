"""Unit and schema-contract tests for Phase 132 / REM-045 typed scripted actions."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml
from pydantic import ValidationError

from stochastic_warfare.combat.unconventional import (
    IEDDetonationEvent,
    UnconventionalWarfareEngine,
)
from stochastic_warfare.core.events import (
    EventBus,
    ScriptedActionAttemptedEvent,
    ScriptedActionCommittedEvent,
    ScriptedActionFailedEvent,
)
from stochastic_warfare.core.types import Position
from stochastic_warfare.simulation.campaign import (
    CampaignManager,
    ScriptedActionDisposition,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    CasualtyPulseActionConfig,
    HBIEDDetonationActionConfig,
    UnitTeleportActionConfig,
    WPFireZoneActionConfig,
)

DATA_DIR = Path(__file__).resolve().parents[3] / "data"


def _base_scenario_dict() -> dict[str, Any]:
    base = yaml.safe_load(
        (DATA_DIR / "scenarios/test_scenario/scenario.yaml").read_text(encoding="utf-8"),
    )
    return {
        "name": "Typed scripted actions unit base",
        "date": base["date"],
        "duration_hours": 1.0,
        "tick_duration_seconds": 10.0,
        "terrain": base["terrain"] | {"width_m": 10000.0, "height_m": 10000.0},
        "sides": [
            {
                "side": "blue",
                "units": [{"unit_type": "m1a2", "count": 1, "position": [1000.0, 1000.0]}],
            },
            {
                "side": "red",
                "units": [{"unit_type": "m1a2", "count": 1, "position": [9000.0, 1000.0]}],
            },
        ],
        "initial_ieds": [
            {
                "position": [2000.0, 2000.0],
                "subtype": "hbied",
                "blast_radius_m": 20.0,
                "concealment": 0.85,
                "emplaced_by": "red_cell",
            },
            {
                "position": [2500.0, 2500.0],
                "subtype": "command_wire",
                "blast_radius_m": 12.0,
                "concealment": 0.70,
                "emplaced_by": "red_cell",
            },
        ],
    }


class TestScriptedActionDiscriminatedSchema:
    """Strict discriminated union validation and fail-closed schema rejections."""

    def test_all_four_typed_families_parse_in_canonical_order(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "act_01_relocate",
                "time_s": 10.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1500.0, 1200.0],
            },
            {
                "action_id": "act_02_casualties",
                "time_s": 20.0,
                "event_type": "casualty_pulse",
                "unit_id": "red_m1a2_0000",
                "casualties": 2,
            },
            {
                "action_id": "act_03_hbied",
                "time_s": 20.0,
                "event_type": "hbied_detonation",
                "obstacle_index": 0,
                "target_unit_id": "blue_m1a2_0000",
            },
            {
                "action_id": "act_04_wp",
                "time_s": 30.0,
                "event_type": "wp_fire_zone",
                "center": [3000.0, 3000.0],
                "radius_m": 75.0,
                "fuel_load": 0.65,
                "duration_s": 1200.0,
            },
        ]
        cfg = CampaignScenarioConfig.model_validate(raw)
        assert isinstance(cfg.scripted_events[0], UnitTeleportActionConfig)
        assert isinstance(cfg.scripted_events[1], CasualtyPulseActionConfig)
        assert isinstance(cfg.scripted_events[2], HBIEDDetonationActionConfig)
        assert isinstance(cfg.scripted_events[3], WPFireZoneActionConfig)
        assert cfg.scripted_events[0].time_s == 10.0
        assert cfg.scripted_events[1].casualties == 2
        assert cfg.scripted_events[2].obstacle_index == 0
        assert cfg.scripted_events[3].radius_m == 75.0

    @pytest.mark.parametrize(
        ("action", "match"),
        [
            # Legacy untyped params bag must be rejected
            (
                {
                    "action_id": "legacy_bag",
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "params": {"unit_id": "blue_m1a2_0000", "position": [1000.0, 1000.0]},
                },
                "params|Extra inputs",
            ),
            # Unknown discriminator
            (
                {
                    "action_id": "bad_kind",
                    "time_s": 10.0,
                    "event_type": "airstrike_magic",
                },
                "event_type|union_tag_invalid",
            ),
            # Missing action_id
            (
                {
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "action_id",
            ),
            # Blank/untrimmed action_id
            (
                {
                    "action_id": "  padded ",
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "action_id",
            ),
            # Negative time_s
            (
                {
                    "action_id": "neg_time",
                    "time_s": -1.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "time_s",
            ),
            # Boolean masquerading as time_s
            (
                {
                    "action_id": "bool_time",
                    "time_s": True,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "time_s",
            ),
            # NaN time_s
            (
                {
                    "action_id": "nan_time",
                    "time_s": float("nan"),
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "time_s|finite",
            ),
            # Time exceeding scenario duration (3600s)
            (
                {
                    "action_id": "past_horizon",
                    "time_s": 3601.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0, 1000.0],
                },
                "horizon|duration",
            ),
            # HBIED missing both obstacle_index and obstacle_id
            (
                {
                    "action_id": "hbied_no_obs",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "target_unit_id": "blue_m1a2_0000",
                },
                "obstacle_index|obstacle_id",
            ),
            # HBIED supplying both obstacle_index and obstacle_id
            (
                {
                    "action_id": "hbied_both_obs",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "obstacle_index": 0,
                    "obstacle_id": "ied_1",
                    "target_unit_id": "blue_m1a2_0000",
                },
                "obstacle_index|obstacle_id",
            ),
            # HBIED out-of-range obstacle_index
            (
                {
                    "action_id": "hbied_bad_idx",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "obstacle_index": 99,
                    "target_unit_id": "blue_m1a2_0000",
                },
                "obstacle_index",
            ),
            # HBIED boolean obstacle_index
            (
                {
                    "action_id": "hbied_bool_idx",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "obstacle_index": False,
                    "target_unit_id": "blue_m1a2_0000",
                },
                "obstacle_index",
            ),
            # Bytes in string field
            (
                {
                    "action_id": "hbied_bytes",
                    "time_s": 10.0,
                    "event_type": "hbied_detonation",
                    "obstacle_index": 0,
                    "target_unit_id": b"blue_m1a2_0000",
                },
                "target_unit_id|string",
            ),
            # WP non-positive radius
            (
                {
                    "action_id": "wp_zero_r",
                    "time_s": 10.0,
                    "event_type": "wp_fire_zone",
                    "center": [2000.0, 2000.0],
                    "radius_m": 0.0,
                },
                "radius_m",
            ),
            # WP fuel_load > 1.0
            (
                {
                    "action_id": "wp_bad_fuel",
                    "time_s": 10.0,
                    "event_type": "wp_fire_zone",
                    "center": [2000.0, 2000.0],
                    "radius_m": 50.0,
                    "fuel_load": 1.5,
                },
                "fuel_load",
            ),
            # WP non-positive duration
            (
                {
                    "action_id": "wp_bad_dur",
                    "time_s": 10.0,
                    "event_type": "wp_fire_zone",
                    "center": [2000.0, 2000.0],
                    "radius_m": 50.0,
                    "duration_s": -10.0,
                },
                "duration_s",
            ),
            # Relocation bad position length
            (
                {
                    "action_id": "bad_pos",
                    "time_s": 10.0,
                    "event_type": "unit_teleport",
                    "unit_id": "blue_m1a2_0000",
                    "position": [1000.0],
                },
                "position",
            ),
            # Casualty pulse non-positive casualties
            (
                {
                    "action_id": "zero_cas",
                    "time_s": 10.0,
                    "event_type": "casualty_pulse",
                    "unit_id": "blue_m1a2_0000",
                    "casualties": 0,
                },
                "casualties",
            ),
            # Casualty pulse boolean casualties
            (
                {
                    "action_id": "bool_cas",
                    "time_s": 10.0,
                    "event_type": "casualty_pulse",
                    "unit_id": "blue_m1a2_0000",
                    "casualties": True,
                },
                "casualties",
            ),
            # Casualty pulse float casualties
            (
                {
                    "action_id": "float_cas",
                    "time_s": 10.0,
                    "event_type": "casualty_pulse",
                    "unit_id": "blue_m1a2_0000",
                    "casualties": 2.0,
                },
                "casualties",
            ),
        ],
    )
    def test_malformed_actions_fail_closed(self, action: dict[str, Any], match: str) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [action]
        with pytest.raises((ValidationError, ValueError), match=match):
            CampaignScenarioConfig.model_validate(raw)

    def test_duplicate_action_id_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "dup_id",
                "time_s": 10.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1200.0, 1000.0],
            },
            {
                "action_id": "dup_id",
                "time_s": 20.0,
                "event_type": "unit_teleport",
                "unit_id": "red_m1a2_0000",
                "position": [8800.0, 1000.0],
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="duplicate|unique"):
            CampaignScenarioConfig.model_validate(raw)

    def test_duplicate_hbied_obstacle_target_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "hbied_a",
                "time_s": 10.0,
                "event_type": "hbied_detonation",
                "obstacle_index": 0,
                "target_unit_id": "blue_m1a2_0000",
            },
            {
                "action_id": "hbied_b",
                "time_s": 20.0,
                "event_type": "hbied_detonation",
                "obstacle_index": 0,
                "target_unit_id": "red_m1a2_0000",
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="duplicate|obstacle"):
            CampaignScenarioConfig.model_validate(raw)

    def test_duplicate_same_time_unit_target_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "move_a",
                "time_s": 10.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1200.0, 1000.0],
            },
            {
                "action_id": "move_b",
                "time_s": 10.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1400.0, 1000.0],
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="duplicate"):
            CampaignScenarioConfig.model_validate(raw)

    def test_duplicate_wp_fire_zone_2d_3d_zero_altitude_alias_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "wp_a",
                "time_s": 15.0,
                "event_type": "wp_fire_zone",
                "center": [3000.0, 3000.0],
                "radius_m": 60.0,
                "fuel_load": 0.7,
                "duration_s": 120.0,
            },
            {
                "action_id": "wp_b",
                "time_s": 15.0,
                "event_type": "wp_fire_zone",
                "center": [3000.0, 3000.0, 0.0],
                "radius_m": 80.0,
                "fuel_load": 0.8,
                "duration_s": 180.0,
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="duplicate"):
            CampaignScenarioConfig.model_validate(raw)

    def test_noncanonical_time_order_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "later_first",
                "time_s": 30.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1500.0, 1400.0],
            },
            {
                "action_id": "earlier_second",
                "time_s": 20.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1300.0, 1200.0],
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="canonical order"):
            CampaignScenarioConfig.model_validate(raw)

    def test_noncanonical_same_time_tiebreak_order_rejected(self) -> None:
        raw = _base_scenario_dict()
        raw["scripted_events"] = [
            {
                "action_id": "z_move",
                "time_s": 20.0,
                "event_type": "unit_teleport",
                "unit_id": "blue_m1a2_0000",
                "position": [1300.0, 1200.0],
            },
            {
                "action_id": "a_move",
                "time_s": 20.0,
                "event_type": "unit_teleport",
                "unit_id": "red_m1a2_0000",
                "position": [8700.0, 1200.0],
            },
        ]
        with pytest.raises((ValidationError, ValueError), match="canonical order"):
            CampaignScenarioConfig.model_validate(raw)


class TestUnconventionalDetonationAtomicity:
    """UnconventionalWarfareEngine rejects repeat detonation and rolls back on publish error."""

    def test_double_detonation_rejected_and_publish_failure_rolls_back(self) -> None:
        bus = EventBus()
        engine = UnconventionalWarfareEngine(bus, np.random.default_rng(7))
        obs_id = engine.emplace_ied(Position(100.0, 200.0, 0.0), "hbied", 25.0, 0.9, "cell_1")
        assert engine.has_ied(obs_id)
        assert engine.is_ied_active(obs_id)

        def fail_once(_event: IEDDetonationEvent) -> None:
            raise RuntimeError("subscriber failed")

        bus.subscribe(IEDDetonationEvent, fail_once)
        ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
        with pytest.raises(RuntimeError, match="subscriber failed"):
            engine.detonate_ied(obs_id, "blue_0", timestamp=ts)
        # Active flag rolled back atomically so retry can succeed cleanly.
        assert engine.is_ied_active(obs_id)

        bus.unsubscribe(IEDDetonationEvent, fail_once)
        result = engine.detonate_ied(obs_id, "blue_0", timestamp=ts)
        assert result.blast_radius_m == 25.0
        assert not engine.is_ied_active(obs_id)

        with pytest.raises(ValueError, match="already"):
            engine.detonate_ied(obs_id, "blue_0", timestamp=ts)


class TestScriptedActionLifecycleStateAndEvents:
    """Typed lifecycle dispositions, events, and standalone checkpoint retry semantics."""

    def test_disposition_enum_events_and_in_flight_capture_rejection(self) -> None:
        from stochastic_warfare.core.types import ModuleId
        from stochastic_warfare.simulation.campaign import ScriptedActionRecord

        assert {d.value for d in ScriptedActionDisposition} == {
            "pending",
            "attempted",
            "committed",
            "failed",
        }
        ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
        attempted = ScriptedActionAttemptedEvent(
            timestamp=ts,
            source=ModuleId.CORE,
            schedule_sha256="a" * 64,
            ordinal=0,
            action_id="act_0",
            action_type="unit_teleport",
            due_time_s=10.0,
            attempt_time_s=10.0,
            attempt_number=1,
        )
        committed = ScriptedActionCommittedEvent(
            timestamp=ts,
            source=ModuleId.CORE,
            schedule_sha256="a" * 64,
            ordinal=0,
            action_id="act_0",
            action_type="unit_teleport",
            due_time_s=10.0,
            commit_time_s=10.0,
            attempt_number=1,
            effect_receipt={"action_type": "unit_teleport"},
        )
        failed = ScriptedActionFailedEvent(
            timestamp=ts,
            source=ModuleId.CORE,
            schedule_sha256="a" * 64,
            ordinal=0,
            action_id="act_0",
            action_type="unit_teleport",
            due_time_s=10.0,
            attempt_time_s=10.0,
            attempt_number=1,
            error_type="RuntimeError",
            error_message="boom",
            rolled_back=True,
        )
        assert attempted.action_id == committed.action_id == failed.action_id == "act_0"
        assert failed.rolled_back is True

        # Manager rejects capturing or restoring an uncommitted ATTEMPTED record.
        decl = UnitTeleportActionConfig(
            action_id="act_0",
            time_s=10.0,
            unit_id="blue_m1a2_0000",
            position=[1200.0, 1000.0],
        )
        mgr = CampaignManager(EventBus(), np.random.default_rng(1), scripted_events=[decl])
        mgr._script_records[0] = ScriptedActionRecord(
            ordinal=0,
            action_id="act_0",
            event_type="unit_teleport",
            due_time_s=10.0,
            disposition=ScriptedActionDisposition.ATTEMPTED,
            attempt_count=1,
            last_attempt_time_s=10.0,
        )
        with pytest.raises(RuntimeError, match="uncommitted in-flight"):
            mgr.get_state()

        failed_record = ScriptedActionRecord(
            ordinal=0,
            action_id="act_0",
            event_type="unit_teleport",
            due_time_s=10.0,
            disposition=ScriptedActionDisposition.FAILED,
            attempt_count=1,
            last_attempt_time_s=10.0,
            failure_reason="RuntimeError: boom",
        )
        mgr._script_records[0] = failed_record
        saved_failed = mgr.get_state()
        assert saved_failed["scripted_events"]["completed"] == []
        assert saved_failed["scripted_events"]["actions"][0]["disposition"] == "failed"

        restored = CampaignManager(EventBus(), np.random.default_rng(1), scripted_events=[decl])
        restored.set_state(saved_failed)
        assert restored.scripted_action_record("act_0") == failed_record

    @pytest.mark.parametrize(
        ("exc_factory", "expected_reason"),
        [
            (lambda: RuntimeError(), "RuntimeError"),
            (lambda: RuntimeError("   \n\t  "), "RuntimeError"),
            (lambda: RuntimeError("  trailing newline\n"), "RuntimeError: trailing newline"),
        ],
    )
    def test_failed_empty_and_whitespace_exception_reasons_round_trip(
        self,
        exc_factory: Any,
        expected_reason: str,
    ) -> None:
        from datetime import timedelta
        from types import SimpleNamespace

        from stochastic_warfare.core.clock import SimulationClock

        decl = UnitTeleportActionConfig(
            action_id="act_0",
            time_s=10.0,
            unit_id="blue_m1a2_0000",
            position=[1200.0, 1000.0],
        )
        bus = EventBus()
        mgr = CampaignManager(bus, np.random.default_rng(1), scripted_events=[decl])

        def boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise exc_factory()

        mgr._dispatch_scripted_event = boom  # type: ignore[method-assign]
        clock = SimulationClock(
            start=datetime(2025, 1, 1, tzinfo=timezone.utc),
            tick_duration=timedelta(seconds=10.0),
        )
        clock.advance()
        ctx = SimpleNamespace(clock=clock, event_bus=bus, scripted_events=[decl])

        with pytest.raises(RuntimeError):
            mgr.check_scripted_events(ctx, clock.elapsed.total_seconds())

        record = mgr.scripted_action_record("act_0")
        assert record.disposition is ScriptedActionDisposition.FAILED
        assert record.failure_reason == expected_reason

        saved = mgr.get_state()
        restored = CampaignManager(EventBus(), np.random.default_rng(1), scripted_events=[decl])
        restored.set_state(saved)
        assert restored.scripted_action_record("act_0") == record
