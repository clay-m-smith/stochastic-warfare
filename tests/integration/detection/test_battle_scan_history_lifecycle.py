"""Production behavioral tests for Phase 138 (REM-051) battle-scoped scan history."""

from __future__ import annotations

import copy
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.detection.detection import (
    BattleScanPruneScope,
    DetectionEngine,
    DetectionScanKey,
)
from stochastic_warfare.detection.fog_of_war import ObserverDetectionWitness
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.engine import SimulationEngine
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

DATA_DIR = Path(__file__).resolve().parents[3] / "data"
SOURCE_LABEL = str((DATA_DIR / "scenarios" / "73_easting" / "scenario.yaml").resolve())
VARIANT_ID = "phase138-scan-history"


def _prepare_fow_scenario(
    *,
    blue_units: list[dict[str, Any]],
    red_units: list[dict[str, Any]],
    reinforcements: list[dict[str, Any]] | None = None,
    fog_of_war: bool = True,
    visibility_m: float = 700.0,
    calibration_overrides: dict[str, Any] | None = None,
    tactical_s: float = 5.0,
) -> PreparedScenario:
    cal: dict[str, Any] = {
        "defensive_sides": ["blue", "red"],
        "enable_fog_of_war": fog_of_war,
        "roe_level": "WEAPONS_HOLD",
    }
    if calibration_overrides:
        cal.update(calibration_overrides)

    config = CampaignScenarioConfig.model_validate(
        {
            "name": "Phase 138 battle-scoped detection scan history",
            "date": "1991-02-26T16:18:00Z",
            "duration_hours": 1.0,
            "era": "modern",
            "tick_resolution": {
                "strategic_s": 3600.0,
                "operational_s": 300.0,
                "tactical_s": tactical_s,
            },
            "weather_conditions": {
                "visibility_m": visibility_m,
                "precipitation": "none",
            },
            "terrain": {
                "width_m": 90_000.0,
                "height_m": 90_000.0,
                "cell_size_m": 500.0,
                "terrain_type": "flat_desert",
            },
            "deployment": {"mode": "manual"},
            "sides": [
                {"side": "blue", "units": blue_units},
                {"side": "red", "units": red_units},
            ],
            "reinforcements": reinforcements or [],
            "objectives": [],
            "victory_conditions": [],
            "calibration_overrides": cal,
        }
    )
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=VARIANT_ID),),
        source_label=SOURCE_LABEL,
    )


def _build_session(
    prepared: PreparedScenario,
    *,
    seed: int = 138,
    battle_config: BattleConfig | None = None,
    campaign_config: CampaignConfig | None = None,
) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=100,
        battle_config=battle_config,
        campaign_config=campaign_config,
        strict_mode=True,
        record_events=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    # Orient red units south toward blue so both sides scan each other symmetrically
    for red_unit in session.context.units_by_side.get("red", ()):
        red_unit.heading = math.pi
    return session


def _scan_map(session: RuntimeSession) -> dict[DetectionScanKey, int]:
    assert session.context.fog_of_war is not None
    snapshot = session.context.fog_of_war.snapshot_scan_history()
    return {
        DetectionScanKey.from_entry(entry): entry.count
        for entry in snapshot.entries
        if entry.scan_identity is not None
    }


def _battle_witnesses(
    session: RuntimeSession,
    unit_ids: set[str],
) -> tuple[ObserverDetectionWitness, ...]:
    assert session.context.fog_of_war is not None
    return tuple(
        w
        for w in session.context.fog_of_war.get_current_detection_witnesses()
        if w.observer_unit_id in unit_ids and w.target_id in unit_ids
    )


def _battle_contacts_state(
    session: RuntimeSession,
    unit_ids: set[str],
) -> dict[str, dict[str, Any]]:
    assert session.context.fog_of_war is not None
    result: dict[str, dict[str, Any]] = {}
    for side in ("blue", "red"):
        wv = session.context.fog_of_war.peek_world_view(side)
        if wv is None:
            result[side] = {}
            continue
        result[side] = {
            cid: contact.get_state()
            for cid, contact in sorted(wv.contacts.items())
            if cid in unit_ids
        }
    return result


def _battle_indexed_decisions(
    session: RuntimeSession,
    unit_ids: set[str],
) -> list[dict[str, Any]]:
    transcript = session.context.rng_manager.get_state()["indexed_fow"]["transcript"]
    decisions: list[dict[str, Any]] = []
    for interval in transcript.get("intervals", ()):
        for entry in interval.get("entries", ()):
            if (
                entry.get("observer_unit_id") in unit_ids
                and entry.get("target_id") in unit_ids
            ):
                decisions.append(entry)
    return decisions


def test_resolving_battle_a_prunes_only_battle_a_and_preserves_battle_b_identically_to_unresolved_control() -> None:
    """Resolving Battle A prunes Battle A scan history once while Battle B matches unresolved control exactly."""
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
    resolved_run = _build_session(prepared, seed=138_001)
    unresolved_control = _build_session(prepared, seed=138_001)
    wiped_negative_control = _build_session(prepared, seed=138_001)

    for sess in (resolved_run, unresolved_control, wiped_negative_control):
        assert len(sess.engine.battle_manager.active_battles) == 2

    b_a_ids = set(resolved_run.engine.battle_manager.active_battles[0].unit_ids)
    b_b_ids = set(resolved_run.engine.battle_manager.active_battles[1].unit_ids)
    assert b_a_ids.isdisjoint(b_b_ids)

    # Accumulate 2 ticks of nonzero scan counts in BOTH Battle A and Battle B
    for _ in range(2):
        assert resolved_run.step() is False
        assert unresolved_control.step() is False
        assert wiped_negative_control.step() is False

    scans_before = _scan_map(resolved_run)
    a_keys_before = {
        k: v
        for k, v in scans_before.items()
        if k.observer_unit_id in b_a_ids and k.target_id in b_a_ids
    }
    b_keys_before = {
        k: v
        for k, v in scans_before.items()
        if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
    }
    assert len(a_keys_before) == 2
    assert len(b_keys_before) == 2
    assert set(a_keys_before.values()) == {2}
    assert set(b_keys_before.values()) == {2}

    # Resolve Battle A in resolved_run ONLY (by eliminating Battle A's red unit)
    red_a = next(
        u for u in resolved_run.context.units_by_side["red"] if u.entity_id in b_a_ids
    )
    object.__setattr__(red_a, "status", UnitStatus.DESTROYED)

    # In negative control, simulate legacy global reset_scan_counts() wipe on resolution
    red_a_neg = next(
        u
        for u in wiped_negative_control.context.units_by_side["red"]
        if u.entity_id in b_a_ids
    )
    object.__setattr__(red_a_neg, "status", UnitStatus.DESTROYED)

    assert resolved_run.step() is False
    assert unresolved_control.step() is False
    assert wiped_negative_control.step() is False
    wiped_negative_control.context.detection_engine.reset_scan_counts()

    # Battle A resolved cleanly; Battle B still active
    assert [b.battle_id for b in resolved_run.engine.battle_manager.active_battles] == [
        "battle_0001",
    ]
    assert len(unresolved_control.engine.battle_manager.active_battles) == 2

    # ONLY Battle A's retired scan identities were pruned; Battle B's counts match unresolved control
    scans_after_resolve = _scan_map(resolved_run)
    control_scans_after = _scan_map(unresolved_control)
    assert not any(
        k.observer_unit_id in b_a_ids or k.target_id in b_a_ids
        for k in scans_after_resolve
    )
    b_scans_resolved = {
        k: v
        for k, v in scans_after_resolve.items()
        if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
    }
    b_scans_control = {
        k: v
        for k, v in control_scans_after.items()
        if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
    }
    assert b_scans_resolved == b_scans_control
    assert set(b_scans_resolved.values()) == {3}

    # Step 2 more ticks and prove Battle B's scan counts, SNR, detection probabilities,
    # contacts, indexed RNG decisions, and Battle B events match unresolved control identically!
    for step_idx in range(2):
        assert resolved_run.step() is False
        assert unresolved_control.step() is False
        assert wiped_negative_control.step() is False

        resolved_b_scans = {
            k: v
            for k, v in _scan_map(resolved_run).items()
            if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
        }
        control_b_scans = {
            k: v
            for k, v in _scan_map(unresolved_control).items()
            if k.observer_unit_id in b_b_ids and k.target_id in b_b_ids
        }
        assert resolved_b_scans == control_b_scans
        assert _battle_witnesses(resolved_run, b_b_ids) == _battle_witnesses(
            unresolved_control,
            b_b_ids,
        )
        assert _battle_contacts_state(resolved_run, b_b_ids) == _battle_contacts_state(
            unresolved_control,
            b_b_ids,
        )
        assert _battle_indexed_decisions(
            resolved_run,
            b_b_ids,
        ) == _battle_indexed_decisions(unresolved_control, b_b_ids)

        if step_idx == 0:
            # Outcome-affecting contrast: wiped negative control drops Battle B's integration gain!
            live_witnesses = _battle_witnesses(resolved_run, b_b_ids)
            wiped_witnesses = _battle_witnesses(wiped_negative_control, b_b_ids)
            assert len(live_witnesses) == 2
            # Because scan_counts dropped from 4 -> 1 (losing +3.01 dB gain),
            # wiped control loses at least one detection and/or drops SNR & Pd sharply!
            wiped_by_observer = {
                (w.side, w.observer_unit_id, w.target_id): w for w in wiped_witnesses
            }
            live_by_observer = {
                (w.side, w.observer_unit_id, w.target_id): w for w in live_witnesses
            }
            assert len(wiped_witnesses) < len(live_witnesses) or all(
                wiped_by_observer[k].snr_db < live_by_observer[k].snr_db - 2.0
                and wiped_by_observer[k].probability
                < live_by_observer[k].probability - 0.10
                for k in live_by_observer
            )
            for k, w_wiped in wiped_by_observer.items():
                w_live = live_by_observer[k]
                assert w_wiped.snr_db < w_live.snr_db - 2.0
                assert w_wiped.probability < w_live.probability - 0.10

    # Battle B recorded events match unresolved control identically
    assert resolved_run.recorder is not None
    assert unresolved_control.recorder is not None
    resolved_b_events = [
        (e.event_type, e.timestamp, e.data)
        for e in resolved_run.recorder.events
        if any(uid in str(e.data) for uid in b_b_ids)
    ]
    control_b_events = [
        (e.event_type, e.timestamp, e.data)
        for e in unresolved_control.recorder.events
        if any(uid in str(e.data) for uid in b_b_ids)
    ]
    assert resolved_b_events == control_b_events


def test_resolving_final_battle_preserves_unrelated_active_non_participant_scan_history() -> None:
    """Resolving the last active battle must not globally clear unrelated active observer scans."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            # Non-participant active pair outside engagement_detection_range_m (1,000 m)
            {"unit_type": "m1a2", "count": 1, "position": [55_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_700.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [55_000.0, 55_950.0, 0.0]},
        ],
        visibility_m=1_500.0,
    )
    session = _build_session(
        prepared,
        seed=138_002,
        battle_config=BattleConfig(engagement_range_m=800.0),
        campaign_config=CampaignConfig(engagement_detection_range_m=800.0),
    )
    bm = session.engine.battle_manager
    assert len(bm.active_battles) == 1
    battle_a = bm.active_battles[0]
    b_a_ids = set(battle_a.unit_ids)
    non_part_ids = {u.entity_id for u in session.context.all_units()} - b_a_ids
    assert len(b_a_ids) == 2
    assert len(non_part_ids) == 2

    # Run 2 ticks: both battle_0000 AND the non-participant pair (950 m apart, within sensor range)
    # accumulate FOW scan counts!
    assert session.step() is False
    assert session.step() is False
    scans_before = _scan_map(session)
    non_part_keys_before = {
        k: v
        for k, v in scans_before.items()
        if k.observer_unit_id in non_part_ids and k.target_id in non_part_ids
    }
    assert len(non_part_keys_before) == 2
    assert set(non_part_keys_before.values()) == {2}

    # Resolve the ONLY active battle
    red_a = next(u for u in session.context.units_by_side["red"] if u.entity_id in b_a_ids)
    object.__setattr__(red_a, "status", UnitStatus.DESTROYED)
    assert session.step() is False
    assert battle_a.active is False
    assert bm.active_battles == []

    # Battle A's scan history was pruned, while unrelated non-participant scans survived!
    scans_after = _scan_map(session)
    assert not any(
        k.observer_unit_id in b_a_ids or k.target_id in b_a_ids for k in scans_after
    )
    for k in non_part_keys_before:
        assert scans_after.get(k, 0) == 3


def test_duplicate_resolution_empty_state_and_no_fow_paths() -> None:
    """Duplicate resolution is idempotent; empty-state and no-FOW resolution succeed cleanly."""
    # 1. Empty-state FOW battle resolution (targets beyond sensor range so scan_counts == {})
    empty_prepared = _prepare_fow_scenario(
        blue_units=[{"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]}],
        red_units=[{"unit_type": "t72m", "count": 1, "position": [5_000.0, 11_000.0, 0.0]}],
        fog_of_war=True,
    )
    empty_session = _build_session(empty_prepared, seed=138_003)
    b0 = empty_session.engine.battle_manager.active_battles[0]
    assert empty_session.step() is False
    assert _scan_map(empty_session) == {}

    red_unit = empty_session.context.units_by_side["red"][0]
    object.__setattr__(red_unit, "status", UnitStatus.DESTROYED)
    assert empty_session.step() is False
    assert b0.active is False
    assert _scan_map(empty_session) == {}

    # Duplicate explicit battle-scoped prune on already-resolved battle is idempotent with 0 RNG drift
    assert empty_session.context.fog_of_war is not None
    rng_before = copy.deepcopy(empty_session.context.rng_manager.get_state())
    scope = BattleScanPruneScope(
        battle_id=b0.battle_id,
        participant_unit_ids=frozenset(b0.unit_ids),
        retired_unit_ids=frozenset({red_unit.entity_id}),
    )
    dup_receipt = empty_session.context.fog_of_war.prune_battle_scan_history(
        scope,
        expected_detection_engine=empty_session.context.detection_engine,
        expected_rng=empty_session.context.rng_manager.get_stream(ModuleId.DETECTION),
    )
    assert dup_receipt.pruned_count == 0
    assert dup_receipt.remaining_count == 0
    assert empty_session.context.rng_manager.get_state() == rng_before

    # 2. No-FOW production path (enable_fog_of_war=False, ScenarioLoader-built FogOfWarManager)
    no_fow_prepared = _prepare_fow_scenario(
        blue_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]}],
        red_units=[{"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_900.0, 0.0]}],
        fog_of_war=False,
    )
    no_fow_session = _build_session(no_fow_prepared, seed=138_004)
    b_nofow = no_fow_session.engine.battle_manager.active_battles[0]
    assert no_fow_session.step() is False
    assert no_fow_session.context.detection_engine.get_scan_count_state() == {}
    object.__setattr__(
        no_fow_session.context.units_by_side["red"][0],
        "status",
        UnitStatus.DESTROYED,
    )
    assert no_fow_session.step() is False
    assert b_nofow.active is False
    assert no_fow_session.context.detection_engine.get_scan_count_state() == {}

    # 3. No-FOW with fog_of_war=None succeeds cleanly
    no_owner_session = _build_session(no_fow_prepared, seed=138_005)
    no_owner_session.context.fog_of_war = None
    assert no_owner_session.step() is False
    object.__setattr__(
        no_owner_session.context.units_by_side["red"][0],
        "status",
        UnitStatus.DESTROYED,
    )
    assert no_owner_session.step() is False
    assert no_owner_session.engine.battle_manager.active_battles == []


def test_battle_merge_and_split_preserve_and_scope_scan_history() -> None:
    """Merge preserves both battles' scan counts; split scopes post-split resolution to the resolved child."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_900.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_900.0, 0.0]},
        ],
        visibility_m=1_500.0,
    )
    session = _build_session(prepared, seed=138_006)
    bm = session.engine.battle_manager
    ctx = session.context
    assert [b.battle_id for b in bm.active_battles] == ["battle_0000", "battle_0001"]
    b0_ids = set(bm.active_battles[0].unit_ids)
    b1_ids = set(bm.active_battles[1].unit_ids)

    # Tick 1: accumulate scans in both disjoint battles
    assert session.step() is False
    scans_t1 = _scan_map(session)
    assert len(scans_t1) == 4
    assert set(scans_t1.values()) == {1}

    # Converge battle_0001 units near battle_0000 (4 km east) -> deterministic merge into battle_0000
    unit_by_id = {u.entity_id: u for u in ctx.all_units()}
    for uid in sorted(b1_ids):
        u = unit_by_id[uid]
        dy = 0.0 if u.side == "blue" else 900.0
        u.position = Position(9_000.0, 5_000.0 + dy, 0.0)
    assert session.step() is False
    assert [b.battle_id for b in bm.active_battles] == ["battle_0000"]

    # Both original pairs retained and incremented their scan counts across merge (count == 2)
    scans_merged = _scan_map(session)
    for key in scans_t1:
        assert scans_merged[key] == 2

    # Separate b1_ids back north -> deterministic disengagement split into battle_0000 & battle_0002
    for uid in sorted(b1_ids):
        u = unit_by_id[uid]
        dy = 0.0 if u.side == "blue" else 900.0
        u.position = Position(5_000.0, 55_000.0 + dy, 0.0)
    assert session.step() is False
    assert [b.battle_id for b in bm.active_battles] == ["battle_0000", "battle_0002"]
    split_child = bm.active_battles[1]
    assert set(split_child.unit_ids) == b1_ids

    # Resolve battle_0000 after split: ONLY battle_0000 retired identities are pruned;
    # split_child (battle_0002) retains its complete pre-merge + post-split scan counts!
    red_0 = next(u for u in ctx.units_by_side["red"] if u.entity_id in b0_ids)
    object.__setattr__(red_0, "status", UnitStatus.DESTROYED)
    assert session.step() is False
    assert [b.battle_id for b in bm.active_battles] == ["battle_0002"]

    scans_post_split_resolve = _scan_map(session)
    assert not any(
        k.observer_unit_id in b0_ids or k.target_id in b0_ids
        for k in scans_post_split_resolve
    )
    b1_surviving = {
        k: v
        for k, v in scans_post_split_resolve.items()
        if k.observer_unit_id in b1_ids and k.target_id in b1_ids
    }
    assert len(b1_surviving) == 2
    assert set(b1_surviving.values()) == {4}


def test_reinforcement_and_target_reappearance_scan_history_policy() -> None:
    """Reinforcements start at zero prior scans; reappearing disengaged targets restart at scan 1."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_950.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_950.0, 0.0]},
        ],
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 10.0,
                "position": [5_000.0, 55_100.0, 0.0],
                "units": [{"unit_type": "m1a2", "count": 1}],
            }
        ],
        visibility_m=700.0,
    )
    session = _build_session(prepared, seed=138_007)
    bm = session.engine.battle_manager
    ctx = session.context
    b_a, b_b = bm.active_battles
    b_a_ids = set(b_a.unit_ids)

    # Tick 1 & Tick 2 (elapsed reaches 10.0s -> reinforcement arrives near Battle B on tick 2!)
    assert session.step() is False
    t1_a_witnesses = _battle_witnesses(session, b_a_ids)
    assert len(t1_a_witnesses) == 2
    assert session.step() is False

    reinf_blue = next(
        u for u in ctx.units_by_side["blue"] if "reinforce" in u.entity_id
    )
    reinf_id = reinf_blue.entity_id
    # On arrival tick 2, reinforcement enters with zero prior scan history -> first scan = 1!
    scans_t2 = _scan_map(session)
    reinf_keys = {
        k: v
        for k, v in scans_t2.items()
        if k.observer_unit_id == reinf_id or k.target_id == reinf_id
    }
    assert len(reinf_keys) == 2
    assert set(reinf_keys.values()) == {1}

    # Tick 3: reinforcement joins Battle B and increments cleanly 1 -> 2
    assert session.step() is False
    assert reinf_id in b_b.unit_ids
    scans_t3 = _scan_map(session)
    for k in reinf_keys:
        assert scans_t3[k] == 2

    # Resolve Battle A via disengagement (move red_a beyond disengagement_range while BOTH stay ACTIVE!)
    red_a = next(u for u in ctx.units_by_side["red"] if u.entity_id in b_a_ids)
    blue_a = next(u for u in ctx.units_by_side["blue"] if u.entity_id in b_a_ids)
    red_a.position = Position(5_000.0, 28_000.0, 0.0)
    assert session.step() is False
    assert b_a.active is False
    assert blue_a.status == UnitStatus.ACTIVE
    assert red_a.status == UnitStatus.ACTIVE

    # Disengaged Battle A pair is pruned cleanly while Battle B (including reinforcement!) survives
    scans_after_disengage = _scan_map(session)
    assert not any(
        k.observer_unit_id in b_a_ids and k.target_id in b_a_ids
        for k in scans_after_disengage
    )
    for k in reinf_keys:
        assert scans_after_disengage[k] == 3

    # Target reappearance: red_a closes back to 950 m of blue_a -> new battle_0002!
    red_a.position = Position(5_000.0, 5_950.0, 0.0)
    assert session.step() is False
    assert len(bm.active_battles) == 2
    reappear_scans = {
        k: v
        for k, v in _scan_map(session).items()
        if k.observer_unit_id in b_a_ids and k.target_id in b_a_ids
    }
    assert len(reappear_scans) == 2
    # Restarted fresh at scan count 1 (zero stale integration gain carried over from resolved Battle A!)
    assert set(reappear_scans.values()) == {1}
    # Next tick advances cleanly 1 -> 2
    assert session.step() is False
    reappear_scans_t2 = {
        k: v
        for k, v in _scan_map(session).items()
        if k.observer_unit_id in b_a_ids and k.target_id in b_a_ids
    }
    assert set(reappear_scans_t2.values()) == {2}
    # Battle B + reinforcement continued undisturbed throughout
    for k in reinf_keys:
        assert _scan_map(session)[k] == 5


def test_invalid_or_detached_fow_owner_fails_closed_with_rollback_on_battle_resolution() -> None:
    """Missing, wrong-type, or detached FOW/detection owners fail closed without mutating state."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_900.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_900.0, 0.0]},
        ],
        visibility_m=1_500.0,
    )

    failure_cases: list[tuple[str, type[Exception], str]] = [
        ("missing_fog", RuntimeError, "requires a FogOfWarManager owner"),
        ("wrong_fog_type", TypeError, "exact FogOfWarManager"),
        ("missing_detection", ValueError, "exact context DetectionEngine"),
        ("detached_detection", ValueError, "context DetectionEngine owner"),
        ("detached_rng", ValueError, "DETECTION generator"),
    ]
    for case_name, exc_type, match in failure_cases:
        session = _build_session(prepared, seed=138_008)
        ctx = session.context
        engine = session.engine
        b_a = engine.battle_manager.active_battles[0]
        assert session.step() is False
        assert session.step() is False
        scans_before = copy.deepcopy(ctx.detection_engine.get_scan_count_state())
        rng_before = copy.deepcopy(ctx.rng_manager.get_state())

        red_a = next(u for u in ctx.units_by_side["red"] if u.entity_id in b_a.unit_ids)
        object.__setattr__(red_a, "status", UnitStatus.DESTROYED)

        orig_fog = ctx.fog_of_war
        orig_det = ctx.detection_engine
        assert orig_fog is not None
        orig_fog_det = orig_fog._detection
        orig_fog_rng = orig_fog._rng

        if case_name == "missing_fog":
            ctx.fog_of_war = None
        elif case_name == "wrong_fog_type":
            ctx.fog_of_war = SimpleNamespace(_detection=orig_det)  # type: ignore[assignment]
        elif case_name == "missing_detection":
            ctx.detection_engine = None
        elif case_name == "detached_detection":
            orig_fog._detection = DetectionEngine(
                rng=ctx.rng_manager.get_stream(ModuleId.DETECTION),
            )
        elif case_name == "detached_rng":
            orig_fog._rng = np.random.Generator(np.random.PCG64(999))

        with pytest.raises(exc_type, match=match):
            engine._prepare_resolved_battle_scan_prune(ctx, b_a)

        # Zero scan-count mutation, zero RNG mutation, battle still active!
        assert orig_det.get_scan_count_state() == scans_before
        assert ctx.rng_manager.get_state() == rng_before
        assert b_a.active is True

        # Repair owner and prove normal engine step now resolves and prunes cleanly
        ctx.fog_of_war = orig_fog
        ctx.detection_engine = orig_det
        orig_fog._detection = orig_fog_det
        orig_fog._rng = orig_fog_rng
        assert session.step() is False
        assert b_a.active is False
        assert not any(
            uid in key for key in ctx.detection_engine.get_scan_count_state() for uid in b_a.unit_ids
        )


def test_engine_step_rolls_back_battle_active_if_fow_owner_corrupted_at_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If FOW scan-prune preparation fails during SimulationEngine.step(), battle.active rolls back."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 5_900.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_900.0, 0.0]},
        ],
        visibility_m=1_500.0,
    )
    session = _build_session(prepared, seed=138_009)
    ctx = session.context
    bm = session.engine.battle_manager
    b_a = bm.active_battles[0]
    assert session.step() is False
    assert session.step() is False

    red_a = next(u for u in ctx.units_by_side["red"] if u.entity_id in b_a.unit_ids)
    object.__setattr__(red_a, "status", UnitStatus.DESTROYED)

    # Corrupt FOW owner after prepare_tactical_interval completes, right before termination check
    orig_check = bm.check_battle_termination
    assert ctx.fog_of_war is not None
    orig_fog_det = ctx.fog_of_war._detection

    def _corrupt_then_check(battle: Any, units_by_side: Any, **kwargs: Any) -> bool:
        result = orig_check(battle, units_by_side, **kwargs)
        if result and battle.battle_id == b_a.battle_id:
            assert ctx.fog_of_war is not None
            ctx.fog_of_war._detection = DetectionEngine(
                rng=ctx.rng_manager.get_stream(ModuleId.DETECTION),
            )
        return result

    monkeypatch.setattr(bm, "check_battle_termination", _corrupt_then_check)
    with pytest.raises(ValueError, match="context DetectionEngine owner"):
        session.step()

    # battle.active rolled back to True and original DetectionEngine scan counts untouched!
    assert b_a.active is True
    assert any(
        uid in key for key in orig_fog_det.get_scan_count_state() for uid in b_a.unit_ids
    )


def test_auto_resolved_minor_battle_prunes_only_its_own_scan_history() -> None:
    """Auto-resolving a minor battle prunes only that battle's identities, preserving surviving battles."""
    prepared = _prepare_fow_scenario(
        blue_units=[
            {"unit_type": "m1a2", "count": 2, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "m1a2", "count": 2, "position": [5_000.0, 5_900.0, 0.0]},
            {"unit_type": "m1a2", "count": 1, "position": [5_000.0, 55_900.0, 0.0]},
        ],
        visibility_m=1_500.0,
    )
    # Battle B (4 units) stays tactical (> auto_resolve_max_units=2);
    # Battle A (2 units) auto-resolves if it forms fresh via _handle_new_battles.
    session = _build_session(
        prepared,
        seed=138_010,
        battle_config=BattleConfig(
            auto_resolve_enabled=False,
            auto_resolve_max_units=2,
        ),
    )
    bm = session.engine.battle_manager
    ctx = session.context
    assert len(bm.active_battles) == 2
    b_large = next(b for b in bm.active_battles if len(b.unit_ids) == 4)
    b_small = next(b for b in bm.active_battles if len(b.unit_ids) == 2)

    assert session.step() is False
    assert session.step() is False
    scans_before = _scan_map(session)
    large_keys = {
        k: v
        for k, v in scans_before.items()
        if k.observer_unit_id in b_large.unit_ids and k.target_id in b_large.unit_ids
    }
    small_keys = {
        k: v
        for k, v in scans_before.items()
        if k.observer_unit_id in b_small.unit_ids and k.target_id in b_small.unit_ids
    }
    assert len(large_keys) > 0
    assert len(small_keys) == 2

    # Enable auto_resolve and route b_small through SimulationEngine._handle_new_battles
    bm._config.auto_resolve_enabled = True
    session.engine._handle_new_battles(
        ctx,
        [b_small],
        logistics_enabled=False,
        logistics_battle_unit_ids=set(),
    )
    assert b_small.active is False
    assert b_large.active is True
    scans_after = _scan_map(session)
    assert not any(
        k.observer_unit_id in b_small.unit_ids and k.target_id in b_small.unit_ids
        for k in scans_after
    )
    for k, v in large_keys.items():
        assert scans_after[k] == v


@pytest.mark.test_evidence("structural_only")
def test_engine_has_no_private_detection_reachthrough_or_global_reset_scan_counts() -> None:
    """Guardrail: SimulationEngine source must not reach into _detection or call reset_scan_counts."""
    import inspect

    source = inspect.getsource(SimulationEngine)
    assert '"_detection"' not in source
    assert "._detection" not in source
    assert "reset_scan_counts" not in source
