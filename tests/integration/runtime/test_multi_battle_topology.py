"""Production-path behavioral tests for Phase 122 (REM-035) multi-battle topology."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.types import Position
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.logistics.supply_classes import SupplyClass
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.aggregation import AggregationConfig
from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig

DATA_DIR = Path(__file__).resolve().parents[3] / "data"
SOURCE_LABEL = str((DATA_DIR / "scenarios" / "73_easting" / "scenario.yaml").resolve())
VARIANT_ID = "phase122-multi-battle"

CLASS_I = int(SupplyClass.CLASS_I)
CLASS_III = int(SupplyClass.CLASS_III)
CLASS_VIII = int(SupplyClass.CLASS_VIII)
CLASS_IX = int(SupplyClass.CLASS_IX)


def _supply_item(supply_class: str, item_id: str, quantity: float) -> dict[str, Any]:
    return {
        "supply_class": supply_class,
        "item_id": item_id,
        "quantity": quantity,
    }


def _logistics_block() -> dict[str, Any]:
    unit_initial = [
        _supply_item("CLASS_I", "water_potable", 100.0),
        _supply_item("CLASS_I", "ration_mre", 50.0),
        _supply_item("CLASS_III", "fuel_diesel", 1000.0),
        _supply_item("CLASS_VIII", "medical_kit_basic", 20.0),
        _supply_item("CLASS_IX", "spare_parts_ground", 20.0),
    ]
    unit_idle = [
        _supply_item("CLASS_I", "water_potable", 4.0),
        _supply_item("CLASS_I", "ration_mre", 1.0),
        _supply_item("CLASS_III", "fuel_diesel", 40.0),
        _supply_item("CLASS_VIII", "medical_kit_basic", 0.5),
        _supply_item("CLASS_IX", "spare_parts_ground", 2.0),
    ]
    unit_combat = [
        _supply_item("CLASS_I", "water_potable", 6.0),
        _supply_item("CLASS_I", "ration_mre", 1.5),
        _supply_item("CLASS_III", "fuel_diesel", 210.0),
        _supply_item("CLASS_VIII", "medical_kit_basic", 1.0),
        _supply_item("CLASS_IX", "spare_parts_ground", 6.0),
    ]
    return {
        "enabled": True,
        "update_interval_seconds": 3600.0,
        "unit_profiles": [
            {
                "side": "blue",
                "unit_type": "m1a1",
                "initial_inventory": copy.deepcopy(unit_initial),
                "maximum_inventory": copy.deepcopy(unit_initial),
                "idle_consumption_per_hour": copy.deepcopy(unit_idle),
                "combat_consumption_per_hour": copy.deepcopy(unit_combat),
            },
            {
                "side": "red",
                "unit_type": "t72m",
                "initial_inventory": copy.deepcopy(unit_initial),
                "maximum_inventory": copy.deepcopy(unit_initial),
                "idle_consumption_per_hour": copy.deepcopy(unit_idle),
                "combat_consumption_per_hour": copy.deepcopy(unit_combat),
            },
        ],
        "route_templates": [],
    }


def _prepare_two_sector_scenario(
    *,
    blue_units: list[dict[str, Any]],
    red_units: list[dict[str, Any]],
    reinforcements: list[dict[str, Any]] | None = None,
    objectives: list[dict[str, Any]] | None = None,
    victory_conditions: list[dict[str, Any]] | None = None,
    fog_of_war: bool = False,
    logistics: dict[str, Any] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
    width_m: float = 80_000.0,
    height_m: float = 80_000.0,
    tactical_s: float = 5.0,
) -> PreparedScenario:
    cal: dict[str, Any] = {
        "defensive_sides": [],
        "enable_fog_of_war": fog_of_war,
        "enable_sensing_aware_standoff": True,
    }
    if calibration_overrides:
        cal.update(calibration_overrides)

    payload: dict[str, Any] = {
        "name": "Phase 122 two-sector multi-battle topology",
        "date": "1991-02-26T16:18:00Z",
        "duration_hours": max(1.0, (tactical_s * 10.0) / 3600.0),
        "era": "modern",
        "tick_resolution": {
            "strategic_s": 3600.0,
            "operational_s": 300.0,
            "tactical_s": tactical_s,
        },
        "weather_conditions": {
            "visibility_m": 5_000.0,
            "precipitation": "none",
        },
        "terrain": {
            "width_m": width_m,
            "height_m": height_m,
            "cell_size_m": 500.0,
            "terrain_type": "flat_desert",
        },
        "deployment": {"mode": "manual"},
        "sides": [
            {"side": "blue", "units": blue_units},
            {"side": "red", "units": red_units},
        ],
        "reinforcements": reinforcements or [],
        "objectives": objectives or [],
        "victory_conditions": victory_conditions or [],
        "calibration_overrides": cal,
    }
    if logistics is not None:
        payload["logistics"] = logistics

    config = CampaignScenarioConfig.model_validate(payload)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=VARIANT_ID),),
        source_label=SOURCE_LABEL,
    )


def _build(
    prepared: PreparedScenario,
    *,
    seed: int = 122,
    battle_config: BattleConfig | None = None,
    aggregation_config: AggregationConfig | None = None,
) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=50,
        record_events=True,
        strict_mode=True,
        battle_config=battle_config,
    )
    if aggregation_config is not None:
        from stochastic_warfare.core.types import ModuleId
        from stochastic_warfare.simulation.aggregation import AggregationEngine

        session.context.aggregation_engine = AggregationEngine(
            config=aggregation_config,
            rng=session.context.rng_manager.get_stream(ModuleId.CORE),
            event_bus=session.context.event_bus,
        )
    return session


def _fuel(session: RuntimeSession, unit_id: str) -> float:
    return session.context.stockpile_manager.get_unit_inventory(unit_id).available(
        CLASS_III,
        "fuel_diesel",
    )


def test_concurrent_same_side_battles_run_disjointly_and_isolate_non_participants() -> None:
    """Two separated blue-vs-red battles run concurrently without dragging in reserves."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            # Sector North (x=5km, y=5km)
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 5_000.0, 0.0]},
            # Sector South (x=5km, y=65km)
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 65_000.0, 0.0]},
            # Distant rear reserve holding objective at (65km, 35km)
            {"unit_type": "m1a1", "count": 1, "position": [65_000.0, 35_000.0, 0.0]},
        ],
        red_units=[
            # Sector North (spaced beyond instant tick-1 kill so battle remains active)
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 5_000.0, 0.0]},
            # Sector South
            {"unit_type": "t72m", "count": 2, "position": [9_500.0, 65_000.0, 0.0]},
            # Distant red reserve at (65km, 70km)
            {"unit_type": "t72m", "count": 1, "position": [65_000.0, 70_000.0, 0.0]},
        ],
        objectives=[
            {
                "objective_id": "rear_depot",
                "name": "Rear Depot",
                "position": [65_000.0, 35_000.0, 0.0],
                "radius_m": 2_000.0,
                "controlling_side": "blue",
            }
        ],
        logistics=_logistics_block(),
        tactical_s=3600.0,
    )
    session = _build(prepared, seed=122)
    bm = session.engine.battle_manager
    ctx = session.context

    # Identify units by initial position
    blue_units = ctx.units_by_side["blue"]
    red_units = ctx.units_by_side["red"]
    blue_north = {u.entity_id for u in blue_units if u.position.northing < 20_000.0}
    blue_south = {u.entity_id for u in blue_units if u.position.northing > 50_000.0}
    blue_reserve = next(u for u in blue_units if 20_000.0 <= u.position.northing <= 50_000.0)
    red_north = next(u for u in red_units if u.position.northing < 20_000.0)
    red_south = {u.entity_id for u in red_units if u.position.easting < 20_000.0 and u.position.northing > 50_000.0}
    red_reserve = next(u for u in red_units if u.position.easting > 50_000.0)

    # 1. Two concurrent same-side-pair battles with strictly disjoint memberships
    assert len(bm.active_battles) == 2
    b_north = next(b for b in bm.active_battles if red_north.entity_id in b.unit_ids)
    b_south = next(b for b in bm.active_battles if b.battle_id != b_north.battle_id)
    assert b_north.involved_sides == ["blue", "red"]
    assert b_south.involved_sides == ["blue", "red"]
    assert b_north.unit_ids == blue_north | {red_north.entity_id}
    assert b_south.unit_ids == blue_south | red_south
    assert b_north.unit_ids.isdisjoint(b_south.unit_ids)
    assert blue_reserve.entity_id not in (b_north.unit_ids | b_south.unit_ids)
    assert red_reserve.entity_id not in (b_north.unit_ids | b_south.unit_ids)

    # 2. Battle centroids reflect exact spatial clusters (~60 km apart)
    centroids = session.engine._compute_battle_positions(ctx)
    assert len(centroids) == 2
    assert abs(centroids[0].northing - centroids[1].northing) > 50_000.0

    reserve_blue_pos_0 = blue_reserve.position
    reserve_red_pos_0 = red_reserve.position

    # 3. Step one tactical interval: both battles execute; reserves untouched;
    #    logistics charges COMBAT once for battle members and IDLE for reserves;
    #    victory objective control preserved.
    assert session.step() is False
    assert blue_reserve.position == reserve_blue_pos_0
    assert red_reserve.position == reserve_red_pos_0
    assert blue_reserve.status is UnitStatus.ACTIVE
    assert red_reserve.status is UnitStatus.ACTIVE
    assert ctx.morale_states[blue_reserve.entity_id] is MoraleState.STEADY

    # Exact REM-020 logistics separation: COMBAT (210 L) vs IDLE (40 L)
    assert 1000.0 - _fuel(session, blue_reserve.entity_id) == pytest.approx(40.0)
    assert 1000.0 - _fuel(session, red_reserve.entity_id) == pytest.approx(40.0)
    for uid in b_north.unit_ids | b_south.unit_ids:
        assert 1000.0 - _fuel(session, uid) == pytest.approx(210.0)

    # Targeting interval contains exact disjoint battles and never targets across battles
    interval = ctx.tactical_targeting.prepared_interval
    assert interval is not None
    assert set(interval.battle_memberships) == {b_north.battle_id, b_south.battle_id}
    assert set(interval.battle_memberships[b_north.battle_id]) == b_north.unit_ids
    assert set(interval.battle_memberships[b_south.battle_id]) == b_south.unit_ids
    for pic in ctx.tactical_targeting.latest_pictures():
        allowed = set(interval.battle_memberships[pic.battle_id])
        for decision in pic.decisions:
            assert decision.shooter_id in allowed
            if decision.target_id is not None:
                assert decision.target_id in allowed

    # Rear objective remains controlled by untouched blue reserve
    assert session.engine.victory_evaluator is not None
    assert session.engine.victory_evaluator._objectives["rear_depot"].controlling_side == "blue"

    # 4. Destroy Sector North's single red unit: Sector North terminates & resolves
    #    independently while Sector South stays active and continues ticking.
    object.__setattr__(red_north, "status", UnitStatus.DESTROYED)
    south_ticks_before = b_south.ticks_executed
    assert session.step() is False

    assert b_north.active is False
    assert b_south.active is True
    assert b_south.ticks_executed == south_ticks_before + 1
    assert blue_reserve.position == reserve_blue_pos_0
    assert blue_reserve.status is UnitStatus.ACTIVE


def test_concurrent_minor_battle_auto_resolve_scopes_strictly_to_battle_members() -> None:
    """Auto-resolve threshold and casualties apply ONLY to the qualifying battle's units."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            # Sector North: 3 blue vs 3 red = 6 units (> auto_resolve_max_units=2)
            {"unit_type": "m1a1", "count": 3, "position": [5_000.0, 5_000.0, 0.0]},
            # Sector South: 1 blue vs 1 red = 2 units (<= auto_resolve_max_units=2)
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 65_000.0, 0.0]},
            # Distant rear reserve: 2 blue units (non-participants)
            {"unit_type": "m1a1", "count": 2, "position": [65_000.0, 35_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 3, "position": [7_000.0, 5_000.0, 0.0]},
            # Start Sector South red 17 km from Sector South blue (outside initial 15 km range)
            {"unit_type": "t72m", "count": 1, "position": [22_000.0, 65_000.0, 0.0]},
        ],
    )
    session = _build(
        prepared,
        seed=122,
        battle_config=BattleConfig(
            auto_resolve_enabled=True,
            auto_resolve_max_units=2,
        ),
    )
    bm = session.engine.battle_manager
    ctx = session.context

    # Only Sector North (6 units) is initially engaged
    assert len(bm.active_battles) == 1
    b_north = bm.active_battles[0]
    assert len(b_north.unit_ids) == 6

    red_south = next(u for u in ctx.units_by_side["red"] if u.position.northing > 50_000.0)
    blue_south = next(u for u in ctx.units_by_side["blue"] if u.position.northing > 50_000.0)
    blue_reserves = [u for u in ctx.units_by_side["blue"] if 20_000.0 <= u.position.northing <= 50_000.0]
    assert len(blue_reserves) == 2

    # Move Sector South red within tactical engagement range of Sector South blue ->
    # spawns a 2-unit battle that qualifies for auto_resolve (2 <= 2) even though
    # global active roster has 10 units!
    red_south.position = Position(6_500.0, 65_000.0, 0.0)
    assert session.step() is False

    # Sector North remains active; Sector South was created and auto-resolved
    assert b_north.active is True
    assert len(bm._battles) == 2
    b_south = next(b for bid, b in bm._battles.items() if bid != b_north.battle_id)
    assert b_south.active is False
    assert b_south.unit_ids == {blue_south.entity_id, red_south.entity_id}

    # Any auto_resolve destruction event MUST belong strictly to Sector South
    assert session.recorder is not None
    ar_destroyed_ids = {
        event.data["unit_id"]
        for event in session.recorder.events
        if event.event_type == "UnitDestroyedEvent" and event.data.get("cause") == "auto_resolve"
    }
    assert ar_destroyed_ids <= b_south.unit_ids
    # Rear reserves are strictly untouched
    assert all(u.status is UnitStatus.ACTIVE for u in blue_reserves)


def test_reinforcement_joins_active_battle_while_distant_reinforcement_stays_outside() -> None:
    """Scheduled reinforcements join an active battle iff within spatial/command bounds."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [9_500.0, 5_000.0, 0.0]},
        ],
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 5.0,
                "position": [4_500.0, 5_000.0, 0.0],
                "units": [{"unit_type": "m1a1", "count": 1}],
            },
            {
                "side": "blue",
                "arrival_time_s": 5.0,
                "position": [65_000.0, 65_000.0, 0.0],
                "units": [{"unit_type": "m1a1", "count": 1}],
            },
        ],
    )
    session = _build(prepared, seed=122)
    bm = session.engine.battle_manager
    ctx = session.context
    assert len(bm.active_battles) == 1
    initial_ids = set(bm.active_battles[0].unit_ids)
    assert len(initial_ids) == 2

    # Tick 1 reaches t=5.0s: reinforcements arrive during step 1 and join on reconciliation
    assert session.step() is False
    all_blue_ids = {u.entity_id for u in ctx.units_by_side["blue"]}
    arrived_ids = all_blue_ids - initial_ids
    assert len(arrived_ids) == 2
    near_reinf = next(
        u.entity_id for u in ctx.units_by_side["blue"]
        if u.entity_id in arrived_ids and u.position.easting < 20_000.0
    )
    far_reinf = next(
        u.entity_id for u in ctx.units_by_side["blue"]
        if u.entity_id in arrived_ids and u.position.easting > 50_000.0
    )

    assert len(bm.active_battles) == 1
    battle = bm.active_battles[0]
    assert near_reinf in battle.unit_ids
    assert far_reinf not in battle.unit_ids

    interval = ctx.tactical_targeting.prepared_interval
    assert interval is not None
    assert near_reinf in interval.battle_memberships[battle.battle_id]
    assert far_reinf not in interval.battle_memberships[battle.battle_id]


def test_production_battle_merge_and_disengagement_split() -> None:
    """Two production battles deterministically merge when closing and split when separating."""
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
    session = _build(prepared, seed=122)
    bm = session.engine.battle_manager
    ctx = session.context

    # Start with 2 concurrent disjoint battles
    assert len(bm.active_battles) == 2
    b0, b1 = bm.active_battles
    assert b0.battle_id == "battle_0000"
    assert b1.battle_id == "battle_0001"
    assert b0.unit_ids.isdisjoint(b1.unit_ids)

    # Tick 1: both execute concurrently
    assert session.step() is False
    assert len(bm.active_battles) == 2
    assert set(ctx.tactical_targeting.prepared_interval.battle_ids) == {
        "battle_0000",
        "battle_0001",
    }

    # Converge battle_0001 units within engagement/mutual-support range of battle_0000
    unit_by_id = {u.entity_id: u for u in ctx.all_units()}
    b1_members = sorted(b1.unit_ids)
    for uid in b1_members:
        u = unit_by_id[uid]
        u.position = Position(
            u.position.easting + 500.0,
            6_000.0,
            0.0,
        )

    # Tick 2: deterministic merge into battle_0000
    assert session.step() is False
    assert [b.battle_id for b in bm.active_battles] == ["battle_0000"]
    assert bm._battles["battle_0001"].active is False
    assert bm.active_battles[0].unit_ids == {u.entity_id for u in ctx.all_units()}
    assert ctx.tactical_targeting.prepared_interval.battle_ids == ("battle_0000",)

    # Separate the former battle_0001 pair > 20 km north while keeping them engaged with each other
    for uid in b1_members:
        u = unit_by_id[uid]
        u.position = Position(
            u.position.easting,
            55_000.0,
            0.0,
        )

    # Tick 3: deterministic disengagement split into battle_0000 and battle_0002
    assert session.step() is False
    assert [b.battle_id for b in bm.active_battles] == ["battle_0000", "battle_0002"]
    assert bm.active_battles[0].unit_ids.isdisjoint(bm.active_battles[1].unit_ids)
    assert set(bm.active_battles[1].unit_ids) == set(b1_members)
    assert ctx.tactical_targeting.prepared_interval.battle_ids == (
        "battle_0000",
        "battle_0002",
    )


def test_resolving_one_concurrent_fow_battle_preserves_surviving_battle_scan_counts() -> None:
    """Resolving Battle A must not wipe Battle B's FOW detection scan counts."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 55_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [5_000.0, 6_000.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [5_000.0, 56_000.0, 0.0]},
        ],
        fog_of_war=True,
        calibration_overrides={
            "defensive_sides": ["blue", "red"],
            "roe_level": "WEAPONS_HOLD",
        },
    )
    session = _build(prepared, seed=122)
    bm = session.engine.battle_manager
    ctx = session.context
    assert len(bm.active_battles) == 2

    # Run two FOW tactical ticks so scan counts accumulate in both sectors
    assert session.step() is False
    assert session.step() is False
    det_eng = getattr(ctx.fog_of_war, "_detection", None)
    assert det_eng is not None
    b_north, b_south = bm.active_battles
    south_ids = set(b_south.unit_ids)
    south_keys_before = {
        key: val
        for key, val in det_eng._scan_counts.items()
        if any(part in south_ids for part in key if isinstance(part, str))
    }
    assert south_keys_before, "Expected nonzero FOW scan counts in surviving battle"

    # Eliminate red in battle_0000 ONLY
    red_north = next(u for u in ctx.units_by_side["red"] if u.entity_id in b_north.unit_ids)
    object.__setattr__(red_north, "status", UnitStatus.DESTROYED)
    assert session.step() is False

    assert b_north.active is False
    assert b_south.active is True
    # Surviving battle's scan counts were NOT wiped to empty!
    for key, before_val in south_keys_before.items():
        assert det_eng._scan_counts.get(key, 0) >= before_val

    # Once the final active battle also resolves, legacy cleanup resets scan counts
    red_south = next(u for u in ctx.units_by_side["red"] if u.entity_id in b_south.unit_ids)
    object.__setattr__(red_south, "status", UnitStatus.DESTROYED)
    assert session.step() is False
    assert b_south.active is False
    assert bm.active_battles == []
    assert det_eng._scan_counts == {}


def test_multi_battle_aggregation_centroids_and_active_protection() -> None:
    """Aggregation uses exact per-battle centroids and never aggregates battle participants."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [5_000.0, 65_000.0, 0.0]},
            # Distant rear cluster eligible for aggregation (> 30 km from both battles)
            {"unit_type": "m1a1", "count": 3, "position": [70_000.0, 35_000.0, 0.0]},
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [6_500.0, 5_000.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [6_500.0, 65_000.0, 0.0]},
        ],
    )
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=25_000.0,
        disaggregate_distance_m=15_000.0,
        min_units_to_aggregate=3,
    )
    session = _build(prepared, seed=122, aggregation_config=agg_cfg)
    ctx = session.context
    bm = session.engine.battle_manager
    assert len(bm.active_battles) == 2

    centroids = session.engine._compute_battle_positions(ctx)
    assert len(centroids) == 2
    assert centroids[0].northing == pytest.approx(5_000.0)
    assert centroids[1].northing == pytest.approx(65_000.0)

    assert ctx.aggregation_engine is not None
    candidates = ctx.aggregation_engine.check_aggregation_candidates(ctx, centroids)
    assert len(candidates) == 1
    battle_member_ids = {uid for b in bm.active_battles for uid in b.unit_ids}
    assert set(candidates[0]).isdisjoint(battle_member_ids)
    assert len(candidates[0]) == 3


def test_multi_battle_deterministic_replay_is_byte_identical() -> None:
    """Two fresh same-seed production runs with concurrent battles replay byte-identically."""
    prepared = _prepare_two_sector_scenario(
        blue_units=[
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 5_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 2, "position": [5_000.0, 55_000.0, 0.0]},
            {"unit_type": "m1a1", "count": 1, "position": [65_000.0, 30_000.0, 0.0]},
        ],
        red_units=[
            # Spaced at 4,800 m so both sectors remain active across 5 ticks
            # while M1A1 GPS/TIS thermals (4,000 m) close into engagement range.
            {"unit_type": "t72m", "count": 2, "position": [9_800.0, 5_000.0, 0.0]},
            {"unit_type": "t72m", "count": 2, "position": [9_800.0, 55_000.0, 0.0]},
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
    run_a = _build(prepared, seed=777)
    run_b = _build(prepared, seed=777)

    for _ in range(5):
        assert run_a.step() is False
        assert run_b.step() is False

    assert run_a.engine.checkpoint() == run_b.engine.checkpoint()
    assert len(run_a.engine.battle_manager.active_battles) == 2
