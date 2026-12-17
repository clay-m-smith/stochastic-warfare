"""v119 checkpoint continuation & fail-closed membership disjointness tests (REM-035)."""

from __future__ import annotations

import copy
import json

import pytest

from stochastic_warfare.core.types import Position
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from tests.integration.runtime.test_multi_battle_topology import (
    _build,
    _prepare_two_sector_scenario,
)


def _encode(state: dict) -> bytes:
    return json.dumps(
        state,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def test_mid_multi_battle_fresh_and_inplace_v119_checkpoint_continuation_exact() -> None:
    """Fresh and in-place v119 restores mid-multi-battle match uninterrupted control identically."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 55_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [65_000.0, 30_000.0, 0.0]},
        ],
        red_units=[
            # Spaced at 4,200 m so both sectors stay active through 6 ticks
            # while M1A1 GPS/TIS thermals (4,000 m) close into engagement range.
            {"unit_type": "t72m", "count": 2, "position": [9_200.0, 5_000.0, 0.0]},
            {"unit_type": "t72m", "count": 2, "position": [9_200.0, 55_000.0, 0.0]},
        ],
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 5.0,
                "position": [4_500.0, 5_000.0, 0.0],
                "units": [{"unit_type": "m1a1", "count": 1}],
            },
        ],
        fog_of_war=True,
    )
    control = _build(prepared, seed=2025)
    for _ in range(2):
        assert control.step() is False

    assert len(control.engine.battle_manager.active_battles) == 2
    cp_bytes = control.engine.checkpoint()
    decoded = json.loads(cp_bytes.decode("utf-8"))
    assert decoded["checkpoint_version"] == _CHECKPOINT_VERSION == 119
    assert len(decoded["battle"]["battles"]) == 2

    # Advance control 4 more steps to create uninterrupted reference
    for _ in range(4):
        assert control.step() is False
    expected_final = control.engine.checkpoint()

    # 1. Fresh runtime restore from v119 bytes
    fresh = _build(prepared, seed=9999)  # intentionally different seed to prove RNG restore
    fresh.engine.restore(cp_bytes)
    assert fresh.engine.checkpoint() == cp_bytes
    assert len(fresh.engine.battle_manager.active_battles) == 2
    for _ in range(4):
        assert fresh.step() is False
    assert fresh.engine.checkpoint() == expected_final

    # 2. In-place restore after mutating the live runtime further forward
    inplace = _build(prepared, seed=2025)
    for _ in range(5):
        assert inplace.step() is False
    assert inplace.engine.checkpoint() != cp_bytes
    inplace.engine.restore(cp_bytes)
    assert inplace.engine.checkpoint() == cp_bytes
    for _ in range(4):
        assert inplace.step() is False
    assert inplace.engine.checkpoint() == expected_final


def test_checkpoint_continuation_across_battle_merge_and_split_is_exact() -> None:
    """Mid-merge and mid-split v119 checkpoint/restore continuation matches control identically."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 5_000.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 55_000.0, 0.0]},
        ],
        calibration_overrides={"defensive_sides": ["blue", "red"]},
    )
    control = _build(prepared, seed=303)
    assert control.step() is False
    assert [b.battle_id for b in control.engine.battle_manager.active_battles] == [
        "battle_0000",
        "battle_0001",
    ]

    # Converge battle_0001 into battle_0000 -> merge on tick 2
    b1_ids = sorted(control.engine.battle_manager.active_battles[1].unit_ids)
    unit_map = {u.entity_id: u for u in control.context.all_units()}
    for uid in b1_ids:
        u = unit_map[uid]
        u.position = Position(u.position.easting + 400.0, 6_000.0, 0.0)
    assert control.step() is False
    assert [b.battle_id for b in control.engine.battle_manager.active_battles] == ["battle_0000"]

    merged_cp = control.engine.checkpoint()
    fresh_after_merge = _build(prepared, seed=1)
    fresh_after_merge.engine.restore(merged_cp)
    assert fresh_after_merge.engine.checkpoint() == merged_cp

    # Separate b1_ids on both control and restored -> split on tick 3
    for sess in (control, fresh_after_merge):
        umap = {u.entity_id: u for u in sess.context.all_units()}
        for uid in b1_ids:
            u = umap[uid]
            u.position = Position(u.position.easting, 55_000.0, 0.0)
        assert sess.step() is False

    assert fresh_after_merge.engine.checkpoint() == control.engine.checkpoint()
    assert [b.battle_id for b in fresh_after_merge.engine.battle_manager.active_battles] == [
        "battle_0000",
        "battle_0002",
    ]

    # Checkpoint post-split and continue identically
    split_cp = control.engine.checkpoint()
    resumed_after_split = _build(prepared, seed=2)
    resumed_after_split.engine.restore(split_cp)
    assert resumed_after_split.engine.checkpoint() == split_cp
    for _ in range(3):
        assert control.step() is False
        assert resumed_after_split.step() is False
    assert resumed_after_split.engine.checkpoint() == control.engine.checkpoint()


def test_corrupt_overlapping_and_unknown_battle_memberships_reject_atomically() -> None:
    """Overlapping active battle memberships and unknown unit IDs fail closed without mutation."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 5_000.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 55_000.0, 0.0]},
        ],
        calibration_overrides={"defensive_sides": ["blue", "red"]},
    )
    source = _build(prepared, seed=404)
    assert source.step() is False
    assert len(source.engine.battle_manager.active_battles) == 2
    valid_bytes = source.engine.checkpoint()
    valid_state = json.loads(valid_bytes.decode("utf-8"))

    b0_id, b1_id = sorted(valid_state["battle"]["battles"])
    shared_unit = valid_state["battle"]["battles"][b0_id]["unit_ids"][0]

    # Case 1: Overlapping active battle membership in battle.battles
    overlap_battle = copy.deepcopy(valid_state)
    overlap_battle["battle"]["battles"][b1_id]["unit_ids"] = sorted(
        set(overlap_battle["battle"]["battles"][b1_id]["unit_ids"]) | {shared_unit}
    )

    # Case 2: Unknown unit_id in battle.battles
    unknown_battle = copy.deepcopy(valid_state)
    unknown_battle["battle"]["battles"][b0_id]["unit_ids"].append("ghost_unit_9999")

    # Case 3: Overlapping battle_memberships in tactical_targeting.prepared_interval
    overlap_targeting = copy.deepcopy(valid_state)
    for entry in overlap_targeting["context"]["tactical_targeting"]["prepared_interval"]["battle_memberships"]:
        if entry["battle_id"] == b1_id:
            entry["unit_ids"] = sorted(set(entry["unit_ids"]) | {shared_unit})

    # Case 4: Unknown unit_id in tactical_targeting.prepared_interval.battle_memberships
    unknown_targeting = copy.deepcopy(valid_state)
    for entry in unknown_targeting["context"]["tactical_targeting"]["prepared_interval"]["battle_memberships"]:
        if entry["battle_id"] == b0_id:
            entry["unit_ids"] = sorted([*entry["unit_ids"], "ghost_unit_9999"])

    target = _build(prepared, seed=505)
    assert target.step() is False
    target_before = target.engine.checkpoint()

    for label, corrupt, pattern in (
        ("overlap-battle", overlap_battle, "overlap"),
        ("unknown-battle", unknown_battle, "invalid unit topology"),
        ("overlap-targeting", overlap_targeting, "overlap"),
        ("unknown-targeting", unknown_targeting, "unregistered unit"),
    ):
        with pytest.raises(ValueError, match=pattern):
            target.engine.restore(_encode(corrupt))
        assert target.engine.checkpoint() == target_before, f"{label} mutated live state on failure"

    # After rejected restores, the live runtime remains healthy and accepts a valid restore
    target.engine.restore(valid_bytes)
    assert target.engine.checkpoint() == valid_bytes
