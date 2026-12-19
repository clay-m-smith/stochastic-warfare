"""Bit-exact parity and fail-closed regression tests for Wave A Slice 4 optimizations."""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from stochastic_warfare.core.clock import SimulationClock
from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import CrewMember, CrewRole, InjuryState, SkillLevel
from stochastic_warfare.simulation.battle import (
    BattleContext,
    BattleManager,
    _movement_target,
    _should_hold_position,
)
from stochastic_warfare.simulation.campaign import CampaignConfig, CampaignManager
from stochastic_warfare.simulation.engine import EngineConfig, SimulationEngine, TickResolution
from stochastic_warfare.simulation.loadouts import WeaponModeledRole
from stochastic_warfare.simulation.movement_diagnostics import (
    MovementDecision,
    MovementDiagnostics,
    MovementReason,
    MovementStage,
    MovementTargetingMembership,
)
from stochastic_warfare.simulation.scenario import (
    CampaignScenarioConfig,
    SimulationContext,
    TerrainConfig,
)
from stochastic_warfare.simulation.tactical_targeting import (
    ContactSource,
    EffectiveRangeBasis,
    FireControlSource,
    TacticalTargetingDecision,
    TacticalTargetingRuntime,
    TargetingDisposition,
)
from stochastic_warfare.simulation.unit_arrays import UnitArrays


def _make_unit(
    entity_id: str,
    side: str,
    easting: float,
    northing: float,
    *,
    max_speed: float = 12.5,
    speed: float = 10.0,
    altitude: float = 0.0,
) -> Unit:
    return Unit(
        entity_id=entity_id,
        position=Position(easting=easting, northing=northing, altitude=altitude),
        name=entity_id,
        unit_type="tank_platoon",
        side=side,
        status=UnitStatus.ACTIVE,
        speed=speed,
        max_speed=max_speed,
    )


def _reference_strategic_movement(
    units_by_side: dict[str, list[Unit]],
    *,
    dt: float,
    speed_frac: float,
) -> dict[str, Position]:
    """Reference implementation of the pre-Slice-4 scalar strategic movement math."""
    cloned = {side: [copy.deepcopy(u) for u in units] for side, units in units_by_side.items()}
    sides = list(cloned.keys())
    for side in sides:
        active_own = [u for u in cloned[side] if u.status == UnitStatus.ACTIVE]
        if not active_own:
            continue
        enemies: list[Unit] = []
        for other_side in sides:
            if other_side != side:
                enemies.extend(u for u in cloned[other_side] if u.status == UnitStatus.ACTIVE)
        if not enemies:
            continue
        for u in active_own:
            if _should_hold_position(u):
                continue
            effective_speed = u.max_speed * speed_frac
            if effective_speed <= 0:
                continue
            tx, ty = _movement_target(u.position, enemies)
            dx = tx - u.position.easting
            dy = ty - u.position.northing
            dist = math.sqrt(dx * dx + dy * dy)
            if dist < 1.0:
                continue
            if len(active_own) > 1:
                own_cx = sum(ou.position.easting for ou in active_own) / len(active_own)
                own_cy = sum(ou.position.northing for ou in active_own) / len(active_own)
                lat_dx = u.position.easting - own_cx
                lat_dy = u.position.northing - own_cy
                perp_x, perp_y = -dy / dist, dx / dist
                lat_proj = lat_dx * perp_x + lat_dy * perp_y
                tx += perp_x * lat_proj
                ty += perp_y * lat_proj
                dx = tx - u.position.easting
                dy = ty - u.position.northing
                dist = math.sqrt(dx * dx + dy * dy)
                if dist < 1.0:
                    continue
            move_dist = min(effective_speed * dt, dist)
            scale = move_dist / dist
            new_e = u.position.easting + dx * scale
            new_n = u.position.northing + dy * scale
            object.__setattr__(
                u,
                "position",
                Position(easting=new_e, northing=new_n, altitude=u.position.altitude),
            )
    return {
        u.entity_id: u.position
        for units in cloned.values()
        for u in units
    }


@pytest.mark.parametrize("units_per_side", [5, 40])
def test_strategic_movement_preserves_bit_exact_ieee754_positions(units_per_side: int) -> None:
    """Optimized strategic movement matches scalar reference bit-for-bit across thresholds."""
    rng = np.random.default_rng(12345 + units_per_side)
    blue_units = [
        _make_unit(
            f"blue_{i:03d}",
            "blue",
            float(rng.uniform(0.0, 20_000.0)),
            float(rng.uniform(0.0, 20_000.0)),
            max_speed=11.3 + (i % 5) * 0.7,
        )
        for i in range(units_per_side)
    ]
    red_units = [
        _make_unit(
            f"red_{i:03d}",
            "red",
            float(rng.uniform(25_000.0, 45_000.0)),
            float(rng.uniform(0.0, 20_000.0)),
            max_speed=10.1 + (i % 4) * 0.9,
        )
        for i in range(units_per_side)
    ]
    # Include an exact distance tie between two red units to verify lowest-index tie break.
    if units_per_side >= 2:
        object.__setattr__(red_units[1], "position", red_units[0].position)

    units_by_side = {"blue": blue_units, "red": red_units}
    expected_positions = _reference_strategic_movement(
        units_by_side,
        dt=300.0,
        speed_frac=0.5,
    )

    cfg = CampaignConfig(strategic_speed_fraction=0.5)
    diag = MovementDiagnostics({u.entity_id: u.side for units in units_by_side.values() for u in units})
    mgr = CampaignManager(EventBus(), np.random.default_rng(0), config=cfg, movement_diagnostics=diag)
    ctx = SimpleNamespace(
        units_by_side=units_by_side,
        clock=SimulationClock(
            start=datetime(2025, 1, 1, tzinfo=timezone.utc),
            tick_duration=timedelta(seconds=300),
        ),
        calibration={},
        movement_diagnostics=diag,
    )
    mgr._execute_strategic_movement(ctx, dt=300.0, stage=MovementStage.OPERATIONAL)

    for side_units in units_by_side.values():
        for u in side_units:
            exp = expected_positions[u.entity_id]
            assert u.position.easting == exp.easting
            assert u.position.northing == exp.northing
            assert u.position.altitude == exp.altitude
            assert diag.get_unit(u.entity_id).decision_count == 1


def _targeting_decision(
    *,
    shooter_id: str = "blue_0",
    shooter_side: str = "blue",
    target_id: str | None = "red_0",
    target_side: str | None = "red",
    battle_id: str = "battle_0",
    engine_tick: int = 1,
) -> TacticalTargetingDecision:
    return TacticalTargetingDecision(
        engine_tick=engine_tick,
        logical_time_s=5.0,
        battle_id=battle_id,
        ordinal=0,
        shooter_id=shooter_id,
        shooter_side=shooter_side,
        shooter_domain=Domain.GROUND,
        target_id=target_id,
        target_side=target_side,
        target_domain=Domain.GROUND if target_id is not None else None,
        distance_m=500.0 if target_id is not None else 0.0,
        weapon_id="gun_1" if target_id is not None else None,
        weapon_source_equipment_index=0 if target_id is not None else None,
        weapon_modeled_role=WeaponModeledRole.GROUND_DIRECT_FIRE if target_id is not None else None,
        ammunition_id="apfsds" if target_id is not None else None,
        physical_max_range_m=2_000.0 if target_id is not None else 0.0,
        predictive_effective_range_m=1_500.0 if target_id is not None else 0.0,
        effective_range_basis=EffectiveRangeBasis.AUTHORED if target_id is not None else None,
        legacy_derived_reference_range_m=1_500.0 if target_id is not None else 0.0,
        contact_source=ContactSource.NON_FOW_LOCAL_OBSERVATION if target_id is not None else ContactSource.NONE,
        observing_unit_id=shooter_id if target_id is not None else None,
        contact_sensor_source_equipment_index=None,
        contact_sensor_id=None,
        contact_sensor_modeled_role=None,
        contact_time_s=5.0 if target_id is not None else None,
        contact_range_m=2_000.0 if target_id is not None else 0.0,
        visibility_bound_m=2_000.0,
        sensing_sensor_source_equipment_index=None,
        sensing_sensor_id=None,
        sensing_sensor_modeled_role=None,
        sensing_range_m=2_000.0 if target_id is not None else 0.0,
        fire_control_source=FireControlSource.DIRECT_VISUAL if target_id is not None else FireControlSource.NONE,
        fire_control_sensor_source_equipment_index=None,
        fire_control_sensor_id=None,
        fire_control_sensor_modeled_role=None,
        fire_control_range_m=2_000.0 if target_id is not None else 0.0,
        disposition=(
            TargetingDisposition.NO_TARGET
            if target_id is None
            else TargetingDisposition.OUTSIDE_EFFECTIVE_RANGE
        ),
        authorized_standoff_m=0.0,
        hold_authorized=False,
        engagement_solution_valid=False,
        sensing_aware_standoff_enabled=True,
        fog_of_war_enabled=False,
        consumable=False,
    )


def test_movement_diagnostics_memoization_preserves_fail_closed_validation() -> None:
    """Memoizing membership validation preserves exact rejection semantics and atomicity."""
    unit_sides = {f"blue_{i}": "blue" for i in range(4)}
    unit_sides.update({f"red_{i}": "red" for i in range(4)})
    diag = MovementDiagnostics(unit_sides)

    valid_membership = MovementTargetingMembership(
        battle_id="battle_0",
        unit_ids=tuple(sorted(unit_sides)),
    )
    decisions = tuple(
        MovementDecision(
            unit_id=uid,
            side=side,
            reason=MovementReason.NO_TARGET,
            attempted_m=0.0,
            pre_position=Position(10.0, 20.0, 0.0),
            post_position=Position(10.0, 20.0, 0.0),
            targeting_decision=_targeting_decision(
                shooter_id=uid,
                shooter_side=side,
                target_id=None,
                target_side=None,
            ),
            targeting_membership=valid_membership,
        )
        for uid, side in sorted(unit_sides.items())
    )
    recorded = diag.record_batch(
        engine_tick=1,
        stage=MovementStage.TACTICAL,
        battle_id="battle_0",
        decisions=decisions,
    )
    assert len(recorded) == 8
    assert diag.get_unit("blue_0").decision_count == 1

    # Distinct membership containing an unregistered unit in a mixed batch must fail closed
    # without mutating previously committed unit totals.
    bad_membership = MovementTargetingMembership(
        battle_id="battle_0",
        unit_ids=tuple(sorted([*unit_sides.keys(), "ghost_unit"])),
    )
    mixed_decisions = (
        MovementDecision(
            unit_id="blue_0",
            side="blue",
            reason=MovementReason.NO_TARGET,
            attempted_m=0.0,
            pre_position=Position(10.0, 20.0, 0.0),
            post_position=Position(10.0, 20.0, 0.0),
            targeting_decision=_targeting_decision(
                shooter_id="blue_0",
                shooter_side="blue",
                target_id=None,
                target_side=None,
                engine_tick=2,
            ),
            targeting_membership=valid_membership,
        ),
        MovementDecision(
            unit_id="blue_1",
            side="blue",
            reason=MovementReason.NO_TARGET,
            attempted_m=0.0,
            pre_position=Position(10.0, 20.0, 0.0),
            post_position=Position(10.0, 20.0, 0.0),
            targeting_decision=_targeting_decision(
                shooter_id="blue_1",
                shooter_side="blue",
                target_id=None,
                target_side=None,
                engine_tick=2,
            ),
            targeting_membership=bad_membership,
        ),
    )
    with pytest.raises(ValueError, match="references an unregistered movement unit"):
        diag.record_batch(
            engine_tick=2,
            stage=MovementStage.TACTICAL,
            battle_id="battle_0",
            decisions=mixed_decisions,
        )
    # Atomic rollback: neither blue_0 nor blue_1 was mutated.
    assert diag.get_unit("blue_0").decision_count == 1
    assert diag.get_unit("blue_1").decision_count == 1

    # Error precedence: shooter omitted from membership must still raise before
    # unregistered-membership failure.
    omitted_and_unregistered = MovementTargetingMembership(
        battle_id="battle_0",
        unit_ids=("ghost_unit", "red_0"),
    )
    with pytest.raises(ValueError, match="omits the decision shooter"):
        diag.record_batch(
            engine_tick=2,
            stage=MovementStage.TACTICAL,
            battle_id="battle_0",
            decisions=(
                MovementDecision(
                    unit_id="blue_0",
                    side="blue",
                    reason=MovementReason.NO_TARGET,
                    attempted_m=0.0,
                    pre_position=Position(10.0, 20.0, 0.0),
                    post_position=Position(10.0, 20.0, 0.0),
                    targeting_decision=_targeting_decision(
                        shooter_id="blue_0",
                        shooter_side="blue",
                        target_id=None,
                        target_side=None,
                        engine_tick=2,
                    ),
                    targeting_membership=omitted_and_unregistered,
                ),
            ),
        )


def test_unit_arrays_from_units_matches_crew_custom_personnel_and_weapons() -> None:
    """Optimized UnitArrays.from_units matches CrewMember, duck-typed crew, and weapon shapes."""
    crew = [
        CrewMember("c0", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5, InjuryState.HEALTHY),
        CrewMember("c1", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5, InjuryState.MINOR_WOUND),
        CrewMember("c2", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5, InjuryState.SERIOUS_WOUND),
        CrewMember("c3", CrewRole.RIFLEMAN, SkillLevel.TRAINED, 0.5, InjuryState.KIA),
    ]
    custom_crew = [
        SimpleNamespace(is_effective=lambda: True),
        SimpleNamespace(is_effective=lambda: False),
    ]
    u1 = _make_unit("b0", "blue", 100.0, 200.0)
    u1.personnel = crew
    u2 = _make_unit("r0", "red", 500.0, 600.0)
    u2.personnel = custom_crew  # type: ignore[assignment]
    object.__setattr__(u2, "fuel_remaining", 0.42)

    attachment_like = SimpleNamespace(
        weapon=SimpleNamespace(definition=SimpleNamespace(max_range_m=3200.0)),
    )
    tuple_like = (SimpleNamespace(definition=SimpleNamespace(max_range_m=1800.0)), ())

    ua = UnitArrays.from_units(
        {"blue": [u1], "red": [u2]},
        morale_states={"b0": 2},
        unit_weapons={"b0": [attachment_like], "r0": [tuple_like]},
    )
    assert ua.positions[0, 0] == 100.0
    assert ua.positions[0, 1] == 200.0
    assert ua.positions[1, 0] == 500.0
    assert ua.positions[1, 1] == 600.0
    assert ua.health[0] == 0.5
    assert ua.health[1] == 0.5
    assert ua.fuel[1] == pytest.approx(0.42)
    assert int(ua.morale_state[0]) == 2
    assert int(ua.morale_state[1]) == 0
    assert ua.max_range[0] == 3200.0
    assert ua.max_range[1] == 1800.0
    assert list(ua.side_mask("blue")) == [True, False]
    assert list(ua.side_mask("unknown")) == [False, False]


def test_forces_within_closing_range_large_kdtree_matches_exact_boundary() -> None:
    """cKDTree fast path for >4096 unit pairs matches exact BattleManager._min_distance."""
    blue = [_make_unit(f"b_{i}", "blue", float(i * 100), 0.0) for i in range(70)]
    red = [_make_unit(f"r_{i}", "red", float(i * 100), 20_000.0) for i in range(70)]

    def _build_engine(threshold_m: float) -> SimpleNamespace:
        clock = SimpleNamespace(
            tick_duration=timedelta(seconds=60),
            set_tick_duration=lambda td: setattr(clock, "tick_duration", td),
        )
        ctx = SimpleNamespace(units_by_side={"blue": blue, "red": red}, clock=clock, heightmap=None)
        engine = SimpleNamespace(
            _ctx=ctx,
            _config=SimpleNamespace(resolution_closing_range_mult=1.0),
            _campaign=SimpleNamespace(_config=SimpleNamespace(engagement_detection_range_m=threshold_m)),
            _battle=SimpleNamespace(active_battles=[], _min_distance=BattleManager._min_distance),
            _resolution=TickResolution.OPERATIONAL,
        )
        return engine

    # Exact boundary: min distance is 20_000.0
    assert SimulationEngine._forces_within_closing_range(_build_engine(20_000.0)) is True
    assert SimulationEngine._forces_within_closing_range(_build_engine(19_999.999)) is False
    assert SimulationEngine._forces_within_closing_range(_build_engine(20_000.001)) is True


def test_selective_los_invalidation_clears_cache_when_vegetation_changes() -> None:
    """Selective LOS invalidation must clear cached LOS entries when vegetation density changes."""

    class _RecordingLOS:
        def __init__(self) -> None:
            self._vegetation_density = 1.0
            self.clear_calls = 0
            self.invalidate_calls: list[set[tuple[int, int]]] = []

        def set_vegetation_density(self, factor: float) -> None:
            self._vegetation_density = max(0.0, min(1.0, factor))

        def clear_los_cache(self) -> None:
            self.clear_calls += 1

        def invalidate_cells(self, dirty_cells: set[tuple[int, int]]) -> None:
            self.invalidate_calls.append(set(dirty_cells))

    class _ToggleSeasons:
        def __init__(self) -> None:
            self.current = SimpleNamespace(vegetation_density=1.0)

        def update(self, dt: float) -> None:
            del dt

    los = _RecordingLOS()
    seasons = _ToggleSeasons()
    blue = _make_unit("b0", "blue", 100.0, 100.0)
    red = _make_unit("r0", "red", 9_000.0, 9_000.0)
    event_bus = EventBus()
    scenario_cfg = CampaignScenarioConfig(
        name="selective-los-veg-test",
        date="2025-01-01T12:00:00Z",
        duration_hours=24.0,
        terrain=TerrainConfig(width_m=10_000.0, height_m=10_000.0, cell_size_m=100.0),
        sides=[
            {"side": "blue", "units": [{"unit_type": "infantry", "count": 1}]},
            {"side": "red", "units": [{"unit_type": "infantry", "count": 1}]},
        ],
    )
    ctx = SimulationContext(
        config=scenario_cfg,
        clock=SimulationClock(
            start=datetime(2025, 1, 1, 12, 0, tzinfo=timezone.utc),
            tick_duration=timedelta(seconds=3600),
        ),
        rng_manager=RNGManager(42),
        event_bus=event_bus,
        units_by_side={"blue": [blue], "red": [red]},
        unit_weapons={"b0": (), "r0": ()},
        unit_sensor_attachments={"b0": (), "r0": ()},
        unit_sensors={"b0": (), "r0": ()},
        equipment_resolutions={"b0": (), "r0": ()},
        tactical_targeting=TacticalTargetingRuntime(
            unit_sides={"b0": "blue", "r0": "red"},
            sensing_aware_standoff_enabled=True,
        ),
        los_engine=los,  # type: ignore[arg-type]
        seasons_engine=seasons,  # type: ignore[arg-type]
    )
    engine = SimulationEngine(
        ctx,
        config=EngineConfig(
            max_ticks=5,
            enable_selective_los_invalidation=True,
            snapshot_interval_ticks=0,
        ),
        campaign_config=CampaignConfig(enable_strategic_movement=False),
    )

    # Tick 1: vegetation density unchanged (1.0 -> 1.0) -> no full clear
    engine.step()
    assert los.clear_calls == 0

    # Tick 2: seasonal vegetation density transitions (1.0 -> 0.5) -> full cache clear
    seasons.current.vegetation_density = 0.5
    engine.step()
    assert los.clear_calls == 1

    # Tick 3: vegetation density stays at 0.5 -> no additional clear
    engine.step()
    assert los.clear_calls == 1


def test_battle_movement_executor_matches_scalar_target_with_filtered_membership() -> None:
    """Battle movement preserves exact scalar-sum centroid parity when battle_member_ids filters enemies."""
    from stochastic_warfare.simulation.battle_movement_executor import DefaultBattleMovementExecutor

    rng = np.random.default_rng(777)
    blue_units = [
        _make_unit(f"blue_{i:02d}", "blue", float(rng.uniform(0.0, 2000.0)), float(rng.uniform(0.0, 2000.0)))
        for i in range(24)
    ]
    red_units = [
        _make_unit(f"red_{i:02d}", "red", float(rng.uniform(5000.0, 7000.0)), float(rng.uniform(0.0, 2000.0)))
        for i in range(24)
    ]
    # Keep 20 units per side in battle membership, leaving 4 excluded per side.
    member_ids = tuple(sorted([u.entity_id for u in blue_units[:20]] + [u.entity_id for u in red_units[:20]]))
    battle = BattleContext(
        battle_id="battle_0000",
        start_tick=1,
        start_time=datetime(2025, 1, 1, tzinfo=timezone.utc),
        involved_sides=["blue", "red"],
        unit_ids=set(member_ids),
    )

    decisions_by_shooter = {
        uid: _targeting_decision(
            shooter_id=uid,
            shooter_side="blue" if uid.startswith("blue_") else "red",
            target_id=None,
            target_side=None,
            battle_id="battle_0000",
            engine_tick=1,
        )
        for uid in member_ids
    }
    targeting_runtime = SimpleNamespace(
        prepared_interval=SimpleNamespace(battle_memberships={"battle_0000": member_ids}),
        decision_for=lambda *, engine_tick, battle_id, shooter_id: decisions_by_shooter.get(shooter_id),
    )

    # Reference: compute exact first-side blue moves with original _movement_target(u.position, filtered_red)
    filtered_red = red_units[:20]
    sorted_blue = sorted(blue_units[:20], key=lambda u: u.entity_id)
    idx_map = {u.entity_id: i for i, u in enumerate(sorted_blue)}
    expected_blue: dict[str, tuple[float, float]] = {}
    for u in blue_units[:20]:
        tx, ty = _movement_target(u.position, filtered_red, enemy_pos_arr=None)
        dx = tx - u.position.easting
        dy = ty - u.position.northing
        dist = math.sqrt(dx * dx + dy * dy)
        lat_offset = (idx_map[u.entity_id] - (len(sorted_blue) - 1) / 2.0) * 50.0
        perp_x, perp_y = -dy / dist, dx / dist
        tx += perp_x * lat_offset
        ty += perp_y * lat_offset
        dx = tx - u.position.easting
        dy = ty - u.position.northing
        dist = math.sqrt(dx * dx + dy * dy)
        move_dist = min(u.speed * 5.0, dist, dist)
        expected_blue[u.entity_id] = (
            u.position.easting + (dx / dist) * move_dist,
            u.position.northing + (dy / dist) * move_dist,
        )

    diag = MovementDiagnostics({u.entity_id: u.side for u in (*blue_units, *red_units)})
    mgr = BattleManager(EventBus(), movement_diagnostics=diag)
    ctx = SimpleNamespace(
        cal_flat={"formation_spacing_m": 50.0},
        tactical_targeting=targeting_runtime,
        unconventional_engine=None,
        movement_diagnostics=diag,
        clock=SimpleNamespace(tick_count=1, current_time=battle.start_time),
        maintenance_engine=None,
        seasons_engine=None,
        weather_engine=None,
        trench_engine=None,
        obscurants_engine=None,
        incendiary_engine=None,
        obstacle_manager=None,
        hydrography_manager=None,
        bridge_infrastructure=None,
        movement_engine=None,
        classification=None,
        cbrn_engine=None,
        logistics_runtime=None,
        sea_state_engine=None,
    )
    units_by_side = {"blue": blue_units, "red": red_units}
    active_enemies = {"blue": red_units, "red": blue_units}
    enemy_pos_arrays = {
        "blue": np.array([(e.position.easting, e.position.northing) for e in red_units], dtype=np.float64),
        "red": np.array([(e.position.easting, e.position.northing) for e in blue_units], dtype=np.float64),
    }

    DefaultBattleMovementExecutor()._execute_movement(
        mgr._executor_owner,
        ctx,  # type: ignore[arg-type]
        units_by_side,
        active_enemies,
        5.0,
        battle=battle,  # type: ignore[arg-type]
        enemy_pos_arrays=enemy_pos_arrays,
    )

    for u in blue_units[:20]:
        exp_e, exp_n = expected_blue[u.entity_id]
        assert u.position.easting == exp_e
        assert u.position.northing == exp_n
    # Excluded non-member units must remain untouched.
    for u in blue_units[20:]:
        assert diag.get_unit(u.entity_id).decision_count == 0
