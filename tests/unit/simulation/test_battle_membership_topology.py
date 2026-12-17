"""Unit tests for Phase 122 (REM-035) multi-battle membership topology."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pytest

from stochastic_warfare.c2.orders.propagation import PropagationResult
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.types import Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.simulation.battle import (
    BattleConfig,
    BattleManager,
)
from stochastic_warfare.simulation.context_checkpoint import (
    _normalize_targeting_battle_memberships,
)
from stochastic_warfare.simulation.tactical_targeting import (
    TacticalTargetingRuntime,
)
from tests.conftest import make_clock

TS = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _unit(
    entity_id: str,
    side: str,
    x: float,
    y: float = 0.0,
    *,
    status: UnitStatus = UnitStatus.ACTIVE,
    parent_id: str | None = None,
) -> Unit:
    unit = Unit(
        entity_id=entity_id,
        position=Position(x, y, 0.0),
        side=side,
        unit_type="infantry",
        status=status,
    )
    if parent_id is not None:
        object.__setattr__(unit, "parent_id", parent_id)
    return unit


class TestBattleConfigValidation:
    """Typed BattleConfig spatial/command clustering parameter validation."""

    def test_valid_defaults_and_overrides(self) -> None:
        cfg = BattleConfig(
            engagement_range_m=8000.0,
            mutual_support_range_m=4000.0,
            command_support_range_m=9000.0,
            disengagement_range_mult=2.5,
        )
        assert cfg.engagement_range_m == 8000.0
        assert cfg.mutual_support_range_m == 4000.0
        assert cfg.command_support_range_m == 9000.0
        assert cfg.disengagement_range_mult == 2.5

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"engagement_range_m": 0.0},
            {"engagement_range_m": -100.0},
            {"engagement_range_m": float("nan")},
            {"engagement_range_m": float("inf")},
            {"mutual_support_range_m": -1.0},
            {"mutual_support_range_m": float("inf")},
            {"command_support_range_m": -1.0},
            {"command_support_range_m": float("nan")},
            {"disengagement_range_mult": 0.5},
            {"disengagement_range_mult": float("nan")},
        ],
    )
    def test_invalid_topology_config_rejected(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValueError):
            BattleConfig(**kwargs)


class TestMultiBattleClusteringAndLifecycle:
    """Spatial/command clustering, reinforcement join, merge, and split."""

    def test_two_separated_same_side_clusters_create_two_disjoint_battles(self) -> None:
        mgr = BattleManager(EventBus(), BattleConfig(engagement_range_m=5000.0))
        units = {
            "blue": [
                _unit("b_north", "blue", 0.0, 0.0),
                _unit("b_south", "blue", 40_000.0, 0.0),
                _unit("b_reserve", "blue", 20_000.0, 20_000.0),
            ],
            "red": [
                _unit("r_north", "red", 2000.0, 0.0),
                _unit("r_south", "red", 42_000.0, 0.0),
                _unit("r_reserve", "red", 20_000.0, -20_000.0),
            ],
        }

        created = mgr.detect_engagement(units, timestamp=TS)
        assert len(created) == 2
        assert len(mgr.active_battles) == 2

        rosters = [b.unit_ids for b in mgr.active_battles]
        assert rosters == [{"b_north", "r_north"}, {"b_south", "r_south"}]
        assert rosters[0].isdisjoint(rosters[1])
        assert "b_reserve" not in rosters[0] | rosters[1]
        assert "r_reserve" not in rosters[0] | rosters[1]

        # Re-detecting unchanged geometry creates zero duplicate battles
        assert mgr.detect_engagement(units, timestamp=TS) == []
        assert len(mgr.active_battles) == 2

    def test_clustering_is_order_invariant(self) -> None:
        units_a = {
            "blue": [
                _unit("b2", "blue", 40_000.0, 0.0),
                _unit("b1", "blue", 0.0, 0.0),
            ],
            "red": [
                _unit("r2", "red", 41_000.0, 0.0),
                _unit("r1", "red", 1000.0, 0.0),
            ],
        }
        units_b = {
            "red": list(reversed(units_a["red"])),
            "blue": list(reversed(units_a["blue"])),
        }

        mgr_a = BattleManager(EventBus(), BattleConfig(engagement_range_m=5000.0))
        mgr_b = BattleManager(EventBus(), BattleConfig(engagement_range_m=5000.0))
        ba = mgr_a.detect_engagement(units_a, timestamp=TS)
        bb = mgr_b.detect_engagement(units_b, timestamp=TS)

        assert [(b.battle_id, b.involved_sides, sorted(b.unit_ids)) for b in ba] == [
            (b.battle_id, b.involved_sides, sorted(b.unit_ids)) for b in bb
        ]

    def test_mutual_support_and_command_parent_clustering_respects_bounds(self) -> None:
        mgr = BattleManager(
            EventBus(),
            BattleConfig(
                engagement_range_m=5000.0,
                mutual_support_range_m=2500.0,
                command_support_range_m=4500.0,
            ),
        )
        # b_lead at (0, 0) engaged with r_lead at (3500, 0).
        # b_support at (0, 2000) (2000m from b_lead <= 2500m mutual_support) -> joins.
        # b_cmd_near at (-4000, 0) (same tactical parent 'bn_1', 4000m <= 4500m
        #   command_support, 4472m from b_support > 2500m, 7500m from r_lead > 5000m) -> joins via command link.
        # b_cmd_far at (-15000, 0) (same parent 'bn_1', 15000m > 4500m) -> excluded.
        # b_unlinked at (0, -4000) (no parent, 4000m from b_lead > 2500m, 5315m from r_lead > 5000m) -> excluded.
        units = {
            "blue": [
                _unit("b_lead", "blue", 0.0, 0.0, parent_id="bn_1"),
                _unit("b_support", "blue", 0.0, 2000.0),
                _unit("b_cmd_near", "blue", -4000.0, 0.0, parent_id="bn_1"),
                _unit("b_cmd_far", "blue", -15_000.0, 0.0, parent_id="bn_1"),
                _unit("b_unlinked", "blue", 0.0, -4000.0),
            ],
            "red": [
                _unit("r_lead", "red", 3500.0, 0.0),
            ],
        }
        created = mgr.detect_engagement(units, timestamp=TS)
        assert len(created) == 1
        assert created[0].unit_ids == {"b_lead", "b_support", "b_cmd_near", "r_lead"}

        # Side-wide virtual division HQ ('blue_hq') must NOT grant command coupling
        mgr_hq = BattleManager(
            EventBus(),
            BattleConfig(
                engagement_range_m=5000.0,
                mutual_support_range_m=2500.0,
                command_support_range_m=4500.0,
            ),
        )
        units_hq = {
            "blue": [
                _unit("b_front", "blue", 0.0, 0.0, parent_id="blue_hq"),
                _unit("b_rear_hq", "blue", -4000.0, 0.0, parent_id="blue_hq"),
            ],
            "red": [
                _unit("r_front", "red", 3500.0, 0.0),
            ],
        }
        created_hq = mgr_hq.detect_engagement(units_hq, timestamp=TS)
        assert len(created_hq) == 1
        assert created_hq[0].unit_ids == {"b_front", "r_front"}

    def test_reinforcement_join_merge_and_disengagement_split(self) -> None:
        mgr = BattleManager(
            EventBus(),
            BattleConfig(
                engagement_range_m=5000.0,
                mutual_support_range_m=2500.0,
                disengagement_range_mult=2.0,
            ),
        )
        b1 = _unit("b1", "blue", 0.0, 0.0)
        r1 = _unit("r1", "red", 1000.0, 0.0)
        b2 = _unit("b2", "blue", 30_000.0, 0.0)
        r2 = _unit("r2", "red", 31_000.0, 0.0)
        b_reinf = _unit("b_reinf", "blue", -25_000.0, 0.0)
        units = {"blue": [b1, b2, b_reinf], "red": [r1, r2]}

        # 1. Creation: two separated battles; b_reinf unengaged
        created = mgr.detect_engagement(units, timestamp=TS)
        assert [b.battle_id for b in created] == ["battle_0000", "battle_0001"]
        assert mgr.active_battles[0].unit_ids == {"b1", "r1"}
        assert mgr.active_battles[1].unit_ids == {"b2", "r2"}

        # 2. Reinforcement join: b_reinf closes into battle_0000 mutual support
        b_reinf.position = Position(-1500.0, 0.0, 0.0)
        assert mgr.detect_engagement(units, timestamp=TS) == []
        assert mgr.active_battles[0].unit_ids == {"b1", "b_reinf", "r1"}
        assert mgr.active_battles[1].unit_ids == {"b2", "r2"}

        # Attach a deferred OODA owner to b2 in battle_0001 to verify merge re-homing
        mgr._pending_decisions["b2"] = 25.0
        mgr._misinterpreted_orders["b2"] = PropagationResult(
            success=True,
            total_delay_s=25.0,
            was_misinterpreted=False,
            misinterpretation_type="",
            comms_quality=1.0,
            degraded=False,
        )
        mgr._deferred_battle_ids["b2"] = "battle_0001"

        # 3. Battle merge: battle_0001 converges within engagement range of battle_0000
        b2.position = Position(2000.0, 0.0, 0.0)
        r2.position = Position(3000.0, 0.0, 0.0)
        assert mgr.detect_engagement(units, timestamp=TS) == []
        assert len(mgr.active_battles) == 1
        merged = mgr.active_battles[0]
        assert merged.battle_id == "battle_0000"
        assert merged.unit_ids == {"b1", "b2", "b_reinf", "r1", "r2"}
        assert mgr._battles["battle_0001"].active is False
        assert mgr._deferred_battle_ids["b2"] == "battle_0000"

        # 4. Individual disengagement: b_reinf retreats > 10km (2x engagement range)
        b_reinf.position = Position(-20_000.0, 0.0, 0.0)
        assert mgr.detect_engagement(units, timestamp=TS) == []
        assert mgr.active_battles[0].unit_ids == {"b1", "b2", "r1", "r2"}

        # 5. Disengagement split: (b2, r2) separate > 10km while remaining engaged with each other
        b2.position = Position(25_000.0, 0.0, 0.0)
        r2.position = Position(26_000.0, 0.0, 0.0)
        split_created = mgr.detect_engagement(units, timestamp=TS)
        assert len(split_created) == 1
        assert split_created[0].battle_id == "battle_0002"
        assert len(mgr.active_battles) == 2
        assert mgr.active_battles[0].unit_ids == {"b1", "r1"}
        assert mgr.active_battles[1].unit_ids == {"b2", "r2"}
        assert mgr._deferred_battle_ids["b2"] == "battle_0002"

    def test_termination_resolution_and_auto_resolve_scope_to_battle_unit_ids(self) -> None:
        mgr = BattleManager(EventBus(), BattleConfig(engagement_range_m=5000.0))
        b1 = _unit("b1", "blue", 0.0, 0.0)
        r1 = _unit("r1", "red", 1000.0, 0.0)
        b2 = _unit("b2", "blue", 40_000.0, 0.0)
        r2 = _unit("r2", "red", 41_000.0, 0.0)
        r_res = _unit("r_res", "red", 80_000.0, 0.0, status=UnitStatus.DESTROYED)
        units = {"blue": [b1, b2], "red": [r1, r2, r_res]}

        battles = mgr.detect_engagement(units, timestamp=TS)
        battle_a, battle_b = battles

        # Destroy r1 in battle_a ONLY; red still has active r2 in battle_b!
        r1.status = UnitStatus.DESTROYED
        assert mgr.check_battle_termination(battle_a, units) is True
        assert mgr.check_battle_termination(battle_b, units) is False

        result_a = mgr.resolve_battle(battle_a, units)
        assert result_a.terminated_by == "force_destroyed_red"
        # Must count ONLY r1 (not r_res from outside battle_a)
        assert result_a.units_destroyed == {"blue": 0, "red": 1}
        assert battle_b.active is True

        # Auto-resolve battle_b with additional unengaged blue/red forces present
        b_ext = [_unit(f"b_ext_{i}", "blue", 90_000.0, 0.0) for i in range(10)]
        r_ext = [_unit(f"r_ext_{i}", "red", 90_000.0, 10_000.0) for i in range(10)]
        units_with_ext = {"blue": [b1, b2, *b_ext], "red": [r1, r2, r_res, *r_ext]}

        mgr.auto_resolve(
            battle_b,
            units_with_ext,
            np.random.default_rng(7),
            clock=make_clock(),
        )
        assert battle_b.active is False
        # Non-participants and battle_a survivors must be untouched by battle_b auto_resolve
        assert b1.status is UnitStatus.ACTIVE
        assert all(u.status is UnitStatus.ACTIVE for u in b_ext + r_ext)


class TestTargetingAndContextMembershipDisjointness:
    """Atomic rejection of overlapping battle memberships in targeting & checkpoint helpers."""

    def test_context_checkpoint_normalize_rejects_overlapping_memberships(self) -> None:
        with pytest.raises(ValueError, match="overlap"):
            _normalize_targeting_battle_memberships(
                {
                    "battle_0000": ("b1", "r1"),
                    "battle_0001": ("b1", "r2"),
                }
            )

    def test_tactical_targeting_enforces_disjointness_on_strict_stage_and_restore(self) -> None:
        runtime = TacticalTargetingRuntime(
            sensing_aware_standoff_enabled=True,
            unit_sides={"b1": "blue", "r1": "red", "r2": "red"},
        )
        with pytest.raises(ValueError, match="overlap"):
            runtime.stage_interval(
                engine_tick=1,
                logical_time_s=5.0,
                fog_of_war_enabled=False,
                unit_sides={"b1": "blue", "r1": "red", "r2": "red"},
                battle_memberships={
                    "battle_0000": ("b1", "r1"),
                    "battle_0001": ("b1", "r2"),
                },
                require_disjoint_memberships=True,
            )

        # Persisted state with overlapping prepared_interval battle_memberships rejects atomically
        before = runtime.get_state()
        corrupt_state = {
            "sensing_aware_standoff_enabled": True,
            "registered_unit_sides": [
                {"unit_id": "b1", "side": "blue"},
                {"unit_id": "r1", "side": "red"},
                {"unit_id": "r2", "side": "red"},
            ],
            "prepared_interval": {
                "engine_tick": 1,
                "logical_time_s": 5.0,
                "fog_of_war_enabled": False,
                "unit_sides": [
                    {"unit_id": "b1", "side": "blue"},
                    {"unit_id": "r1", "side": "red"},
                    {"unit_id": "r2", "side": "red"},
                ],
                "battle_memberships": [
                    {"battle_id": "battle_0000", "unit_ids": ["b1", "r1"]},
                    {"battle_id": "battle_0001", "unit_ids": ["b1", "r2"]},
                ],
            },
            "published_battle_ids": ["battle_0000", "battle_0001"],
            "latest_pictures": [],
            "latest_engagement_revalidations": [],
        }
        with pytest.raises(ValueError, match="overlap"):
            runtime.stage_state(corrupt_state)
        assert runtime.get_state() == before
