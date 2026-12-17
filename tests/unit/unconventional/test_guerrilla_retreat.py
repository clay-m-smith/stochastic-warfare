"""Phase 68g / Phase 119 (REM-032): Guerrilla retreat and concealment boundary tests.

Verifies that guerrilla disengagement:
- physically retreats away from enemies when concealment is disabled or outside
  a populated area without mutating morale;
- enters typed non-morale ``ConcealmentState.CONCEALED`` inside populated areas
  via ``PopulationManager`` without writing ``UnitStatus.ROUTING`` or touching
  ``MoraleRuntime``;
- fails closed when concealment is enabled without a ``PopulationManager``.
"""

from __future__ import annotations

import copy
import math
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from tests.conftest import make_clock

from stochastic_warfare.combat.concealment import (
    ConcealmentState,
    GuerrillaBlendFailedEvent,
    GuerrillaConcealedEvent,
    GuerrillaConcealmentConfig,
)
from stochastic_warfare.combat.unconventional import (
    GuerrillaConfig,
    UnconventionalWarfareEngine,
)
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.unit_classes.ground import GroundUnit
from stochastic_warfare.morale.runtime import MoraleRegistration, MoraleRuntime
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.battle import BattleManager
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.terrain.population import (
    PopulationConfig,
    PopulationManager,
)


def _rng(seed: int = 42) -> np.random.Generator:
    return np.random.Generator(np.random.PCG64(seed))


def _make_guerrilla(
    entity_id: str = "insurgent_1",
    position: Position | None = None,
) -> GroundUnit:
    pos = position or Position(1000, 1000, 0)
    u = GroundUnit(entity_id=entity_id, position=pos, max_speed=5.0)
    object.__setattr__(u, "status", UnitStatus.ACTIVE)
    object.__setattr__(u, "speed", 5.0)
    object.__setattr__(u, "unit_type", "insurgent_squad")
    return u


def _make_enemy(entity_id: str = "enemy1", position: Position | None = None) -> GroundUnit:
    pos = position or Position(500, 1000, 0)
    u = GroundUnit(entity_id=entity_id, position=pos, max_speed=15.0)
    object.__setattr__(u, "status", UnitStatus.ACTIVE)
    return u


def _make_population(density_per_km2: float) -> PopulationManager:
    grid = np.full((10, 10), float(density_per_km2), dtype=np.float64)
    return PopulationManager(
        grid,
        PopulationConfig(origin_easting=0.0, origin_northing=0.0, cell_size=500.0),
    )


class TestRetreatDirection:
    """Guerrilla retreat moves unit away from nearest enemy."""

    def test_retreat_away_from_enemy(self) -> None:
        """Unit at (1000,1000) with enemy at (500,1000) retreats east (+easting)."""
        guerrilla = _make_guerrilla(position=Position(1000, 1000, 0))
        enemy = _make_enemy(position=Position(500, 1000, 0))

        gp = guerrilla.position
        ep = enemy.position
        dx = ep.easting - gp.easting
        dy = ep.northing - gp.northing
        dist = math.sqrt(dx * dx + dy * dy)

        retreat_distance = 2000.0
        rx = -dx / dist * retreat_distance
        ry = -dy / dist * retreat_distance

        new_pos = Position(gp.easting + rx, gp.northing + ry, gp.altitude)
        assert new_pos.easting == pytest.approx(3000.0)
        assert new_pos.northing == pytest.approx(1000.0)

    def test_retreat_distance_matches_calibration(self) -> None:
        """Retreat distance should match calibration retreat_distance_m."""
        schema = CalibrationSchema(retreat_distance_m=3000.0)
        assert schema.retreat_distance_m == 3000.0

        default = CalibrationSchema()
        assert default.retreat_distance_m == 2000.0

    def test_non_guerrilla_units_unaffected(self) -> None:
        """Units without insurgent/militia/guerrilla in unit_type skip the check."""
        unit = _make_guerrilla(entity_id="tank1", position=Position(1000, 1000, 0))
        object.__setattr__(unit, "unit_type", "m1a2_abrams")
        att_type = getattr(unit, "unit_type", "").lower()
        assert not any(kw in att_type for kw in ("insurgent", "militia", "guerrilla"))


class TestDisengageEvaluation:
    """Disengage evaluation produces correct decisions."""

    def test_high_casualty_triggers_disengage(self) -> None:
        uw = UnconventionalWarfareEngine(
            EventBus(),
            _rng(),
            config_guerrilla=GuerrillaConfig(disengage_threshold=0.3),
        )
        disengage, _blend = uw.evaluate_guerrilla_disengage("g1", 0.5, in_populated_area=False)
        assert disengage is True

    def test_low_casualty_no_disengage(self) -> None:
        uw = UnconventionalWarfareEngine(
            EventBus(),
            _rng(),
            config_guerrilla=GuerrillaConfig(disengage_threshold=0.3),
        )
        disengage, _blend = uw.evaluate_guerrilla_disengage("g1", 0.1, in_populated_area=False)
        assert disengage is False


class TestConcealmentBoundary:
    """Phase 119 non-morale concealment owner never impersonates morale collapse."""

    @staticmethod
    def _build_fixture(
        *,
        concealment_config: GuerrillaConcealmentConfig,
        population_manager: PopulationManager | None,
    ) -> tuple[
        BattleManager,
        SimpleNamespace,
        GroundUnit,
        GroundUnit,
        MoraleRuntime,
        RNGManager,
        list[Event],
    ]:
        guerrilla = _make_guerrilla(position=Position(1000, 1000, 0))
        enemy = _make_enemy(position=Position(500, 1000, 0))
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        rng_manager = RNGManager(68)
        combat_rng = rng_manager.get_stream(ModuleId.COMBAT)
        pop_rng = rng_manager.get_stream(ModuleId.POPULATION)
        unconventional = UnconventionalWarfareEngine(
            bus,
            combat_rng,
            config_guerrilla=GuerrillaConfig(disengage_threshold=0.3, blend_probability=1.0),
            config_concealment=concealment_config,
            population_rng=pop_rng,
        )
        manager = BattleManager(event_bus=bus)
        manager._cumulative_casualties[guerrilla.entity_id] = 4

        morale_runtime = MoraleRuntime(
            bus,
            rng_manager.get_stream(ModuleId.MORALE),
        )
        morale_runtime.register_units(
            (
                MoraleRegistration(guerrilla.entity_id, MoraleState.STEADY),
                MoraleRegistration(enemy.entity_id, MoraleState.STEADY),
            ),
            {
                guerrilla.entity_id: guerrilla,
                enemy.entity_id: enemy,
            },
        )
        context = SimpleNamespace(
            calibration={
                "enable_unconventional_warfare": True,
                "guerrilla_disengage_threshold": 0.3,
                "retreat_distance_m": 2000.0,
            },
            clock=make_clock(),
            config=SimpleNamespace(
                behavior_rules={},
                latitude=0.0,
                longitude=0.0,
            ),
            engagement_engine=object(),
            morale_runtime=morale_runtime,
            morale_states=morale_runtime.states,
            population_manager=population_manager,
            rng_manager=rng_manager,
            rout_engine=morale_runtime.rout_engine,
            unconventional_engine=unconventional,
            unit_weapons={},
        )
        return manager, context, guerrilla, enemy, morale_runtime, rng_manager, events

    def test_populated_blend_commits_non_morale_concealment(self) -> None:
        manager, context, guerrilla, enemy, morale_runtime, rng_manager, events = (
            self._build_fixture(
                concealment_config=GuerrillaConcealmentConfig(
                    enabled=True,
                    disengage_threshold=0.3,
                    base_blend_probability=1.0,
                    min_concealment_duration_s=600.0,
                    max_concealment_duration_s=600.0,
                ),
                population_manager=_make_population(2000.0),
            )
        )
        combat_rng = rng_manager.get_stream(ModuleId.COMBAT)
        morale_rng = rng_manager.get_stream(ModuleId.MORALE)
        pop_rng = rng_manager.get_stream(ModuleId.POPULATION)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)
        morale_before = copy.deepcopy(morale_rng.bit_generator.state)
        pop_before = copy.deepcopy(pop_rng.bit_generator.state)

        pending = manager._execute_engagements(
            context,
            {"blue": [guerrilla], "red": [enemy]},
            {"blue": [enemy], "red": [guerrilla]},
            {
                "blue": np.array([[500.0, 1000.0]], dtype=np.float64),
                "red": np.array([[1000.0, 1000.0]], dtype=np.float64),
            },
            dt=1.0,
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            _unit_index={guerrilla.entity_id: guerrilla, enemy.entity_id: enemy},
        )

        assert pending == []
        uw = context.unconventional_engine
        assert uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.CONCEALED
        assert uw.is_unit_concealed(guerrilla.entity_id) is True
        assert guerrilla.position == Position(1000.0, 1000.0, 0.0)
        assert guerrilla.speed == 0.0
        # Core REM-032 invariant: never impersonates morale collapse
        assert guerrilla.status is UnitStatus.ACTIVE
        assert morale_runtime.states[guerrilla.entity_id] is MoraleState.STEADY
        assert morale_runtime.record_for(guerrilla.entity_id).generation == 0
        # RNG stream ownership: COMBAT advanced; MORALE and POPULATION untouched
        assert combat_rng.bit_generator.state != combat_before
        assert morale_rng.bit_generator.state == morale_before
        assert pop_rng.bit_generator.state == pop_before
        assert len(events) == 1
        assert isinstance(events[0], GuerrillaConcealedEvent)
        assert events[0].unit_id == guerrilla.entity_id
        assert events[0].population_density_per_km2 == pytest.approx(2000.0)

    def test_unpopulated_area_falls_back_to_physical_retreat(self) -> None:
        manager, context, guerrilla, enemy, morale_runtime, rng_manager, events = (
            self._build_fixture(
                concealment_config=GuerrillaConcealmentConfig(
                    enabled=True,
                    disengage_threshold=0.3,
                    base_blend_probability=1.0,
                ),
                population_manager=_make_population(50.0),  # < 300 people/km²
            )
        )
        combat_rng = rng_manager.get_stream(ModuleId.COMBAT)
        morale_rng = rng_manager.get_stream(ModuleId.MORALE)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)
        morale_before = copy.deepcopy(morale_rng.bit_generator.state)

        assert manager._execute_engagements(
            context,
            {"blue": [guerrilla], "red": [enemy]},
            {"blue": [enemy], "red": [guerrilla]},
            {
                "blue": np.array([[500.0, 1000.0]], dtype=np.float64),
                "red": np.array([[1000.0, 1000.0]], dtype=np.float64),
            },
            dt=1.0,
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            _unit_index={guerrilla.entity_id: guerrilla, enemy.entity_id: enemy},
        ) == []

        assert context.unconventional_engine.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.ACTIVE
        assert guerrilla.position == Position(3000.0, 1000.0, 0.0)
        assert guerrilla.status is UnitStatus.ACTIVE
        assert morale_runtime.states[guerrilla.entity_id] is MoraleState.STEADY
        assert combat_rng.bit_generator.state == combat_before
        assert morale_rng.bit_generator.state == morale_before
        assert len(events) == 1
        assert isinstance(events[0], GuerrillaBlendFailedEvent)
        assert events[0].reason == "below_density_threshold"

    def test_disabled_concealment_retreats_with_zero_events_or_rng(self) -> None:
        manager, context, guerrilla, enemy, morale_runtime, rng_manager, events = (
            self._build_fixture(
                concealment_config=GuerrillaConcealmentConfig(enabled=False),
                population_manager=_make_population(2000.0),
            )
        )
        combat_rng = rng_manager.get_stream(ModuleId.COMBAT)
        morale_rng = rng_manager.get_stream(ModuleId.MORALE)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)
        morale_before = copy.deepcopy(morale_rng.bit_generator.state)

        assert manager._execute_engagements(
            context,
            {"blue": [guerrilla], "red": [enemy]},
            {"blue": [enemy], "red": [guerrilla]},
            {
                "blue": np.array([[500.0, 1000.0]], dtype=np.float64),
                "red": np.array([[1000.0, 1000.0]], dtype=np.float64),
            },
            dt=1.0,
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            _unit_index={guerrilla.entity_id: guerrilla, enemy.entity_id: enemy},
        ) == []

        assert context.unconventional_engine.is_unit_concealed(guerrilla.entity_id) is False
        assert guerrilla.position == Position(3000.0, 1000.0, 0.0)
        assert guerrilla.status is UnitStatus.ACTIVE
        assert morale_runtime.states[guerrilla.entity_id] is MoraleState.STEADY
        assert combat_rng.bit_generator.state == combat_before
        assert morale_rng.bit_generator.state == morale_before
        assert events == []

    def test_enabled_concealment_without_population_manager_fails_closed(self) -> None:
        manager, context, guerrilla, enemy, morale_runtime, rng_manager, events = (
            self._build_fixture(
                concealment_config=GuerrillaConcealmentConfig(
                    enabled=True,
                    base_blend_probability=1.0,
                ),
                population_manager=None,
            )
        )
        combat_rng = rng_manager.get_stream(ModuleId.COMBAT)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)

        with pytest.raises(RuntimeError, match="PopulationManager"):
            manager._execute_engagements(
                context,
                {"blue": [guerrilla], "red": [enemy]},
                {"blue": [enemy], "red": [guerrilla]},
                {
                    "blue": np.array([[500.0, 1000.0]], dtype=np.float64),
                    "red": np.array([[1000.0, 1000.0]], dtype=np.float64),
                },
                dt=1.0,
                timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
                _unit_index={guerrilla.entity_id: guerrilla, enemy.entity_id: enemy},
            )

        assert guerrilla.position == Position(1000.0, 1000.0, 0.0)
        assert guerrilla.status is UnitStatus.ACTIVE
        assert morale_runtime.states[guerrilla.entity_id] is MoraleState.STEADY
        assert combat_rng.bit_generator.state == combat_before
        assert events == []
