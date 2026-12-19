"""v119 checkpoint continuation & fail-closed scan-history rollback tests (REM-051)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.detection.detection import BattleScanPruneScope
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from tests.integration.detection.test_battle_scan_history_lifecycle import (
    _build_session,
    _prepare_fow_scenario,
    _scan_map,
)


def _encode(state: dict[str, Any]) -> bytes:
    return json.dumps(
        state,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def test_v119_fresh_and_inplace_checkpoint_continuation_after_battle_a_resolution_is_exact() -> None:
    """Post-resolution pruned scan history survives fresh & in-place v119 restore byte-for-byte."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_950.0, 0.0]},
        ],
        visibility_m=700.0,
    )
    control = _build_session(prepared, seed=138_101)
    b_a, b_b = control.engine.battle_manager.active_battles
    b_a_ids = set(b_a.unit_ids)
    b_b_ids = set(b_b.unit_ids)

    # Accumulate scan history in both battles, then resolve Battle A
    assert control.step() is False
    assert control.step() is False
    red_a = next(u for u in control.context.units_by_side["red"] if u.entity_id in b_a_ids)
    object.__setattr__(red_a, "status", UnitStatus.DESTROYED)
    assert control.step() is False

    assert b_a.active is False
    assert b_b.active is True

    # Capture v119 checkpoint bytes right after Battle A resolved
    cp_bytes = control.engine.checkpoint()
    decoded = json.loads(cp_bytes.decode("utf-8"))
    assert decoded["checkpoint_version"] == _CHECKPOINT_VERSION == 120
    fow_scans = decoded["context"]["fog_of_war"]["scan_counts"]
    det_scans = decoded["context"]["detection_engine"]["scan_counts"]
    assert fow_scans == det_scans
    assert len(fow_scans) == 2
    assert not any(uid in key for key in fow_scans for uid in b_a_ids)
    assert all(any(uid in key for uid in b_b_ids) for key in fow_scans)

    # Advance control 4 more ticks (including continued Battle B integration gain, then resolving Battle B)
    assert control.step() is False
    assert control.step() is False
    red_b = next(u for u in control.context.units_by_side["red"] if u.entity_id in b_b_ids)
    object.__setattr__(red_b, "status", UnitStatus.DESTROYED)
    assert control.step() is False
    assert control.step() is False
    assert control.engine.battle_manager.active_battles == []
    assert _scan_map(control) == {}
    expected_final = control.engine.checkpoint()

    # 1. Fresh runtime restore (different seed!) must continue identically byte-for-byte
    fresh = _build_session(prepared, seed=999_138)
    fresh.engine.restore(cp_bytes)
    assert fresh.engine.checkpoint() == cp_bytes
    assert _scan_map(fresh) == {
        k: v
        for k, v in _scan_map(fresh).items()
        if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
    }
    assert fresh.step() is False
    assert fresh.step() is False
    red_b_fresh = next(u for u in fresh.context.units_by_side["red"] if u.entity_id in b_b_ids)
    object.__setattr__(red_b_fresh, "status", UnitStatus.DESTROYED)
    assert fresh.step() is False
    assert fresh.step() is False
    assert fresh.engine.checkpoint() == expected_final
    assert fresh.recorder is not None and control.recorder is not None
    assert fresh.recorder.get_state() == control.recorder.get_state()

    # 2. In-place restore after advancing/mutating the live runtime further forward
    inplace = _build_session(prepared, seed=138_101)
    for _ in range(5):
        assert inplace.step() is False
    assert inplace.engine.checkpoint() != cp_bytes
    inplace.engine.restore(cp_bytes)
    assert inplace.engine.checkpoint() == cp_bytes
    assert inplace.step() is False
    assert inplace.step() is False
    red_b_inplace = next(
        u for u in inplace.context.units_by_side["red"] if u.entity_id in b_b_ids
    )
    object.__setattr__(red_b_inplace, "status", UnitStatus.DESTROYED)
    assert inplace.step() is False
    assert inplace.step() is False
    assert inplace.engine.checkpoint() == expected_final
    assert inplace.recorder is not None
    assert inplace.recorder.get_state() == control.recorder.get_state()


def test_v119_checkpoint_before_resolution_and_across_reappearance_matches_control() -> None:
    """Checkpointing pre-resolution and continuing through disengagement + reappearance is exact."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_950.0, 0.0]},
        ],
        visibility_m=700.0,
    )
    control = _build_session(prepared, seed=138_102)
    b_a_ids = set(control.engine.battle_manager.active_battles[0].unit_ids)
    assert control.step() is False
    assert control.step() is False
    pre_cp = control.engine.checkpoint()

    fresh = _build_session(prepared, seed=42_138)
    fresh.engine.restore(pre_cp)
    assert fresh.engine.checkpoint() == pre_cp

    # Disengage Battle A, then reappear on BOTH control and fresh
    for sess in (control, fresh):
        red_a = next(u for u in sess.context.units_by_side["red"] if u.entity_id in b_a_ids)
        red_a.position = Position(5_000.0, 28_000.0, 0.0)
        assert sess.step() is False
    assert fresh.engine.checkpoint() == control.engine.checkpoint()

    for sess in (control, fresh):
        red_a = next(u for u in sess.context.units_by_side["red"] if u.entity_id in b_a_ids)
        red_a.position = Position(5_000.0, 5_950.0, 0.0)
        assert sess.step() is False
        assert sess.step() is False
    assert fresh.engine.checkpoint() == control.engine.checkpoint()
    assert _scan_map(fresh) == _scan_map(control)


def test_v119_corrupt_scan_history_payloads_reject_atomically_with_clean_retry() -> None:
    """Every corrupt or topology-divergent scan_counts payload rolls back atomically before mutation."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_950.0, 0.0]},
        ],
        visibility_m=700.0,
    )
    source = _build_session(prepared, seed=138_103)
    assert source.step() is False
    assert source.step() is False
    valid_bytes = source.engine.checkpoint()
    valid_state = json.loads(valid_bytes.decode("utf-8"))

    target = _build_session(prepared, seed=138_203)
    assert target.step() is False
    baseline_target_bytes = target.engine.checkpoint()

    # Build exact corruption matrix covering both FOW and DetectionEngine scan_counts
    valid_key = next(iter(valid_state["context"]["fog_of_war"]["scan_counts"]))
    parsed_key = json.loads(valid_key.removeprefix("observer-v1:"))
    blue_obs = parsed_key[1] if parsed_key[0] == "blue" else parsed_key[4]
    red_tgt = parsed_key[4] if parsed_key[0] == "blue" else parsed_key[1]
    eq_idx = parsed_key[2]
    sensor_id = parsed_key[3]

    def _corrupt_both(scan_dict: dict[str, int]) -> dict[str, Any]:
        st = copy.deepcopy(valid_state)
        st["context"]["fog_of_war"]["scan_counts"] = copy.deepcopy(scan_dict)
        st["context"]["detection_engine"]["scan_counts"] = copy.deepcopy(scan_dict)
        return st

    divergent = copy.deepcopy(valid_state)
    divergent["context"]["detection_engine"]["scan_counts"] = {}

    cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "unknown_side",
            _corrupt_both(
                {f'observer-v1:["green","{blue_obs}",{eq_idx},"{sensor_id}","{red_tgt}"]': 2}
            ),
            "unknown reporting side",
        ),
        (
            "wrong_observer_side",
            _corrupt_both(
                {f'observer-v1:["blue","{red_tgt}",{eq_idx},"{sensor_id}","{blue_obs}"]': 2}
            ),
            "observer does not belong to its reporting side",
        ),
        (
            "unknown_target",
            _corrupt_both(
                {f'observer-v1:["blue","{blue_obs}",{eq_idx},"{sensor_id}","ghost_unit_99"]': 2}
            ),
            "absent from the staged roster",
        ),
        (
            "friendly_target",
            _corrupt_both(
                {f'observer-v1:["blue","{blue_obs}",{eq_idx},"{sensor_id}","{blue_obs}"]': 2}
            ),
            "hostile to the reporting side",
        ),
        (
            "wrong_equipment_index",
            _corrupt_both(
                {f'observer-v1:["blue","{blue_obs}",99,"{sensor_id}","{red_tgt}"]': 2}
            ),
            "exact observer sensor attachment",
        ),
        (
            "wrong_sensor_id",
            _corrupt_both(
                {f'observer-v1:["blue","{blue_obs}",{eq_idx},"bogus_sensor","{red_tgt}"]': 2}
            ),
            "exact observer sensor attachment",
        ),
        (
            "fow_detection_divergence",
            divergent,
            "disagree with DetectionEngine state",
        ),
    ]

    for _label, corrupt_state, match in cases:
        with pytest.raises(ValueError, match=match):
            target.engine.restore(_encode(corrupt_state))
        # Exact atomic rollback: zero mutation across entire engine!
        assert target.engine.checkpoint() == baseline_target_bytes

    # Clean valid retry succeeds after all rejections
    target.engine.restore(valid_bytes)
    assert target.engine.checkpoint() == valid_bytes


def test_disabled_fow_rejects_observer_scan_counts_and_active_prune_blocks_checkpoint() -> None:
    """Disabled-FOW rejects observer scan counts atomically; active scan prune blocks capture."""
    # 1. Disabled-FOW checkpoint rejects injected 5-tuple observer scan counts
    disabled_prepared = _prepare_fow_scenario(
        blue_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]}],
        red_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]}],
        fog_of_war=False,
    )
    disabled = _build_session(disabled_prepared, seed=138_104)
    assert disabled.step() is False
    baseline_bytes = disabled.engine.checkpoint()
    corrupt_disabled = json.loads(baseline_bytes.decode("utf-8"))
    blue_id = disabled.context.units_by_side["blue"][0].entity_id
    red_id = disabled.context.units_by_side["red"][0].entity_id
    att = disabled.context.unit_sensor_attachments[blue_id][0]
    injected_key = (
        f'observer-v1:["blue","{blue_id}",{att.source_equipment_index},'
        f'"{att.sensor.sensor_id}","{red_id}"]'
    )
    corrupt_disabled["context"]["fog_of_war"]["scan_counts"] = {injected_key: 1}
    corrupt_disabled["context"]["detection_engine"]["scan_counts"] = {injected_key: 1}

    with pytest.raises(ValueError, match="observer scan-count state"):
        disabled.engine.restore(_encode(corrupt_disabled))
    assert disabled.engine.checkpoint() == baseline_bytes

    # 2. Active uncommitted scan prune blocks checkpoint capture until committed or aborted
    enabled_prepared = _prepare_fow_scenario(
        blue_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]}],
        red_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]}],
        fog_of_war=True,
    )
    enabled = _build_session(enabled_prepared, seed=138_105)
    assert enabled.step() is False
    b0 = enabled.engine.battle_manager.active_battles[0]
    assert enabled.context.fog_of_war is not None
    scope = BattleScanPruneScope(
        battle_id=b0.battle_id,
        participant_unit_ids=frozenset(b0.unit_ids),
    )
    plan = enabled.context.fog_of_war.prepare_battle_scan_prune(
        scope,
        expected_detection_engine=enabled.context.detection_engine,
        expected_rng=enabled.context.rng_manager.get_stream(ModuleId.DETECTION),
    )
    with pytest.raises(RuntimeError, match="active scan-history prune"):
        enabled.engine.checkpoint()
    enabled.context.fog_of_war.abort_battle_scan_prune(plan)
    cp_after_abort = enabled.engine.checkpoint()
    assert json.loads(cp_after_abort.decode("utf-8"))["checkpoint_version"] == 120


def test_same_seed_multi_battle_scan_history_replay_is_byte_identical() -> None:
    """Two fresh same-seed runs resolving Battle A while Battle B runs are byte-identical."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_950.0, 0.0]},
        ],
        visibility_m=700.0,
    )
    run1 = _build_session(prepared, seed=138_999)
    run2 = _build_session(prepared, seed=138_999)
    b_a_ids = set(run1.engine.battle_manager.active_battles[0].unit_ids)

    for _ in range(2):
        assert run1.step() is False
        assert run2.step() is False
    for sess in (run1, run2):
        red_a = next(u for u in sess.context.units_by_side["red"] if u.entity_id in b_a_ids)
        object.__setattr__(red_a, "status", UnitStatus.DESTROYED)
    for _ in range(3):
        assert run1.step() is False
        assert run2.step() is False

    assert run1.engine.checkpoint() == run2.engine.checkpoint()
    assert run1.recorder is not None and run2.recorder is not None
    assert run1.recorder.get_state() == run2.recorder.get_state()
    assert _scan_map(run1) == _scan_map(run2)
    assert all(
        k.observer_unit_id not in b_a_ids and k.target_id not in b_a_ids
        for k in _scan_map(run1)
    )
