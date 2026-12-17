"""Unit tests for logistics/prisoners.py — Phase 120 / REM-033 POW lifecycle & surrender transaction."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError

from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.personnel import CrewMember, CrewRole, InjuryState, SkillLevel
from stochastic_warfare.entities.unit_classes.aerial import AerialUnit, AirPosture, FlightState
from stochastic_warfare.entities.unit_classes.naval import NavalUnit
from stochastic_warfare.logistics.events import (
    PrisonerCapturedEvent,
    PrisonerEscapedEvent,
    PrisonerReleasedEvent,
    PrisonerSupplyShortfallEvent,
    PrisonerTransferredEvent,
)
from stochastic_warfare.logistics.prisoners import (
    PrisonerConfig,
    PrisonerEngine,
    PrisonerStatus,
    SurrenderTransactionResult,
    select_capturing_unit,
    unit_can_capture,
)
from stochastic_warfare.logistics.stockpile import StockpileManager
from stochastic_warfare.logistics.supply_classes import SupplyClass, SupplyInventory
from stochastic_warfare.morale.events import SurrenderEvent
from stochastic_warfare.morale.rout import RoutEngine, RoutState
from stochastic_warfare.morale.runtime import MoraleRegistration, MoraleRuntime
from stochastic_warfare.morale.state import MoraleState, MoraleTransitionCause

_TS = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
_POS = Position(1000.0, 2000.0, 0.0)


def _crew(unit_id: str, count: int, *, kia_count: int = 0) -> list[CrewMember]:
    members: list[CrewMember] = []
    for i in range(count):
        role = CrewRole.COMMANDER if i == 0 else CrewRole.RIFLEMAN
        injury = InjuryState.KIA if i >= count - kia_count else InjuryState.HEALTHY
        members.append(
            CrewMember(
                member_id=f"{unit_id}_m{i:02d}",
                role=role,
                skill=SkillLevel.TRAINED,
                experience=0.5,
                injury=injury,
            ),
        )
    return members


def _unit(
    unit_id: str,
    side: str,
    *,
    easting: float = 1000.0,
    northing: float = 2000.0,
    status: UnitStatus = UnitStatus.ACTIVE,
    domain: Domain = Domain.GROUND,
    crew_count: int = 10,
    kia_count: int = 0,
) -> Unit:
    return Unit(
        entity_id=unit_id,
        position=Position(easting, northing, 0.0),
        side=side,
        domain=domain,
        status=status,
        speed=5.0 if status is UnitStatus.ROUTING else 0.0,
        max_speed=10.0,
        personnel=_crew(unit_id, crew_count, kia_count=kia_count),
    )


def _make_engine(
    seed: int = 42,
    config: PrisonerConfig | None = None,
    *,
    runtime_owned: bool = False,
) -> tuple[PrisonerEngine, EventBus]:
    bus = EventBus()
    rng = RNGManager(seed).get_stream(ModuleId.LOGISTICS)
    engine = PrisonerEngine(
        event_bus=bus,
        rng=rng,
        config=config,
        runtime_owned=runtime_owned,
    )
    return engine, bus


def _make_surrender_pair(
    *,
    seed: int = 120,
    config: PrisonerConfig | None = None,
    blue_easting: float = 1000.0,
    red_easting: float = 1500.0,
    red_status: UnitStatus = UnitStatus.ROUTING,
    red_morale: MoraleState = MoraleState.ROUTED,
    red_crew: int = 12,
    red_kia: int = 2,
    blue_crew: int = 10,
) -> tuple[PrisonerEngine, MoraleRuntime, EventBus, RNGManager, Unit, Unit]:
    bus = EventBus()
    rng_mgr = RNGManager(seed)
    morale_rng = rng_mgr.get_stream(ModuleId.MORALE)
    logistics_rng = rng_mgr.get_stream(ModuleId.LOGISTICS)
    rout_engine = RoutEngine(bus, morale_rng)
    morale_runtime = MoraleRuntime(bus, morale_rng, rout_engine=rout_engine)
    prisoner_engine = PrisonerEngine(
        bus,
        logistics_rng,
        config=config,
        runtime_owned=True,
    )
    blue = _unit("blue_1", "blue", easting=blue_easting, status=UnitStatus.ACTIVE, crew_count=blue_crew)
    red = _unit(
        "red_1",
        "red",
        easting=red_easting,
        status=red_status,
        crew_count=red_crew,
        kia_count=red_kia,
    )
    morale_runtime.register_units(
        (
            MoraleRegistration("blue_1", MoraleState.STEADY),
            MoraleRegistration("red_1", red_morale),
        ),
        {"blue_1": blue, "red_1": red},
    )
    if red_morale is MoraleState.ROUTED:
        rout_engine._active_routs["red_1"] = RoutState(
            unit_id="red_1",
            direction_rad=1.0,
            speed_factor=1.5,
        )
    return prisoner_engine, morale_runtime, bus, rng_mgr, blue, red


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestPrisonerConfig:
    def test_strict_validation_and_immutability(self) -> None:
        cfg = PrisonerConfig()
        assert cfg.guard_ratio == 10
        assert cfg.processing_time_hours == 2.0
        assert cfg.evacuation_delay_hours == 12.0
        assert cfg.ration_mre_per_prisoner_per_hour == pytest.approx(0.125)
        assert cfg.water_liters_per_prisoner_per_hour == pytest.approx(0.2375)

        with pytest.raises(ValidationError):
            PrisonerConfig(unknown_field=1)  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            PrisonerConfig(guard_ratio=0)
        with pytest.raises(ValidationError):
            PrisonerConfig(guard_ratio=True)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            PrisonerConfig(capture_radius_m=-5.0)
        with pytest.raises(ValidationError):
            PrisonerConfig(initial_escape_base_prob=1.5)
        with pytest.raises(ValidationError):
            cfg.guard_ratio = 5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Captor eligibility & provenance
# ---------------------------------------------------------------------------


class TestCaptorSelection:
    def test_selects_nearest_active_opposing_unit_with_lexicographic_tie_break(self) -> None:
        target = _unit("red_1", "red", easting=1000.0, status=UnitStatus.ROUTING)
        far = _unit("blue_a", "blue", easting=2500.0)
        tie_b = _unit("blue_b", "blue", easting=1500.0)
        tie_a = _unit("blue_0", "blue", easting=500.0)  # equidistant 500m, smaller ID
        inactive = _unit("blue_dead", "blue", easting=1010.0, status=UnitStatus.DESTROYED)
        friendly = _unit("red_ally", "red", easting=1005.0, status=UnitStatus.ACTIVE)

        chosen = select_capturing_unit(
            target,
            [far, tie_b, inactive, friendly, tie_a],
            max_radius_m=2000.0,
        )
        assert chosen is not None
        assert chosen[0].entity_id == "blue_0"
        assert chosen[1] == pytest.approx(500.0)

    def test_rejects_airborne_aircraft_and_submerged_submarines(self) -> None:
        ground_target = _unit("red_g", "red", easting=1000.0, status=UnitStatus.ROUTING)
        airborne = AerialUnit(
            entity_id="blue_air",
            position=Position(1000.0, 2000.0, 500.0),
            side="blue",
            domain=Domain.AERIAL,
            flight_state=FlightState.AIRBORNE,
            air_posture=AirPosture.ON_STATION,
        )
        ok_air, _ = unit_can_capture(airborne, ground_target, max_radius_m=2000.0)
        assert not ok_air

        grounded_target = AerialUnit(
            entity_id="red_air_gnd",
            position=Position(1000.0, 2000.0, 0.0),
            side="red",
            domain=Domain.AERIAL,
            status=UnitStatus.ROUTING,
            flight_state=FlightState.GROUNDED,
            air_posture=AirPosture.GROUNDED,
        )
        ground_captor = _unit("blue_g", "blue", easting=1200.0)
        ok_gnd, _ = unit_can_capture(ground_captor, grounded_target, max_radius_m=2000.0)
        assert ok_gnd

        submerged_captor = NavalUnit(
            entity_id="blue_sub",
            position=Position(1000.0, 2000.0, 0.0),
            side="blue",
            domain=Domain.SUBMARINE,
            is_submarine=True,
            depth=50.0,
        )
        naval_target = NavalUnit(
            entity_id="red_ship",
            position=Position(1000.0, 2000.0, 0.0),
            side="red",
            domain=Domain.NAVAL,
            status=UnitStatus.ROUTING,
        )
        ok_sub, _ = unit_can_capture(submerged_captor, naval_target, max_radius_m=2000.0)
        assert not ok_sub

        surface_captor = NavalUnit(
            entity_id="blue_ship",
            position=Position(1500.0, 2000.0, 0.0),
            side="blue",
            domain=Domain.NAVAL,
        )
        ok_nav, dist = unit_can_capture(surface_captor, naval_target, max_radius_m=2000.0)
        assert ok_nav
        assert dist == pytest.approx(500.0)


# ---------------------------------------------------------------------------
# Standalone capture (non-runtime-owned) & runtime-owned bypass guard
# ---------------------------------------------------------------------------


class TestCapture:
    def test_capture_creates_group(self) -> None:
        engine, _ = _make_engine()
        group = engine.capture("u1", 12, _POS, "red")
        assert group.count == 12
        assert group.initial_count == 12
        assert group.side_captured == "red"
        assert group.status == PrisonerStatus.UNPROCESSED

    def test_capture_publishes_event(self) -> None:
        engine, bus = _make_engine()
        events: list[Event] = []
        bus.subscribe(PrisonerCapturedEvent, events.append)
        engine.capture("u1", 5, _POS, "red", timestamp=_TS)
        assert len(events) == 1
        assert events[0].prisoner_count == 5

    def test_runtime_owned_forbids_direct_capture_bypass(self) -> None:
        engine, _ = _make_engine(runtime_owned=True)
        with pytest.raises(RuntimeError, match="execute_surrender"):
            engine.capture("u1", 5, _POS, "red", timestamp=_TS)
        assert engine.total_prisoners() == 0

    def test_total_prisoners(self) -> None:
        engine, _ = _make_engine()
        engine.capture("u1", 10, _POS, "red")
        engine.capture("u2", 5, _POS, "red")
        assert engine.total_prisoners() == 15

    def test_get_group(self) -> None:
        engine, _ = _make_engine()
        g = engine.capture("u1", 10, _POS, "red")
        assert engine.get_group(g.group_id) is g

    def test_get_group_missing_raises(self) -> None:
        engine, _ = _make_engine()
        with pytest.raises(KeyError):
            engine.get_group("nonexistent")


# ---------------------------------------------------------------------------
# One Typed Atomic Surrender Transaction & Controls
# ---------------------------------------------------------------------------


class TestAtomicSurrenderTransaction:
    def test_surrender_commits_morale_status_route_personnel_and_ordered_events(self) -> None:
        engine, morale, bus, _rng_mgr, blue, red = _make_surrender_pair(
            red_crew=12,
            red_kia=2,
            blue_easting=1000.0,
            red_easting=1400.0,
        )
        observed: list[tuple[str, MoraleState, UnitStatus, int]] = []

        def _record(ev: Event) -> None:
            observed.append((
                type(ev).__name__,
                morale.states["red_1"],
                red.status,
                engine.total_prisoners(),
            ))

        bus.subscribe(Event, _record)
        receipt = engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=120.0,
            cause=MoraleTransitionCause.STOCHASTIC,
        )

        assert isinstance(receipt, SurrenderTransactionResult)
        assert morale.states["red_1"] is MoraleState.SURRENDERED
        assert red.status is UnitStatus.SURRENDERED
        assert red.speed == 0.0
        assert "red_1" not in morale.rout_engine._active_routs
        assert receipt.living_personnel_count == 10  # 12 total - 2 KIA
        assert receipt.personnel_surrendered + receipt.personnel_escaped == 10
        assert len(receipt.captured_member_ids) == receipt.personnel_surrendered
        assert len(receipt.escaped_member_ids) == receipt.personnel_escaped
        assert not (set(receipt.captured_member_ids) & set(receipt.escaped_member_ids))
        # KIA members excluded
        kia_ids = {m.member_id for m in red.personnel if m.injury is InjuryState.KIA}
        assert not (kia_ids & set(receipt.captured_member_ids))
        assert not (kia_ids & set(receipt.escaped_member_ids))

        # Ordered events published ONLY AFTER full commit
        expected_types = ["MoraleStateChangeEvent", "SurrenderEvent"]
        if receipt.personnel_surrendered > 0:
            expected_types.append("PrisonerCapturedEvent")
        assert [row[0] for row in observed] == expected_types
        for _name, m_state, u_status, pow_total in observed:
            assert m_state is MoraleState.SURRENDERED
            assert u_status is UnitStatus.SURRENDERED
            assert pow_total == receipt.personnel_surrendered

    def test_negative_controls_reject_without_rng_or_state_mutation(self) -> None:
        engine, morale, bus, rng_mgr, blue, red = _make_surrender_pair()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        morale_before = copy.deepcopy(rng_mgr.get_stream(ModuleId.MORALE).bit_generator.state)
        log_before = copy.deepcopy(rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state)
        rec_before = morale.record_for("red_1")

        # 1. No captor
        with pytest.raises(ValueError, match="capturing unit"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=None,
                timestamp=_TS,
                current_time_s=60.0,
            )

        # 2. Out-of-range captor
        far_blue = _unit("blue_far", "blue", easting=9000.0)
        with pytest.raises(ValueError, match="not an eligible captor"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=far_blue,
                timestamp=_TS,
                current_time_s=60.0,
            )

        # 3. Inactive captor
        dead_blue = _unit("blue_dead", "blue", easting=1500.0, status=UnitStatus.DESTROYED)
        with pytest.raises(ValueError, match="not an eligible captor"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=dead_blue,
                timestamp=_TS,
                current_time_s=60.0,
            )

        # 4. Sentinel datetime.min timestamp
        with pytest.raises(ValueError, match="datetime.min"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=blue,
                timestamp=datetime.min,
                current_time_s=60.0,
            )

        assert morale.record_for("red_1") == rec_before
        assert red.status is UnitStatus.ROUTING
        assert "red_1" in morale.rout_engine._active_routs
        assert engine.total_prisoners() == 0
        assert rng_mgr.get_stream(ModuleId.MORALE).bit_generator.state == morale_before
        assert rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state == log_before
        assert events == []

    def test_inactive_and_duplicate_surrender_rejected_before_rng_or_events(self) -> None:
        # Inactive (DESTROYED) surrendering unit
        engine, morale, bus, rng_mgr, blue, red = _make_surrender_pair(
            red_status=UnitStatus.DESTROYED,
            red_morale=MoraleState.ROUTED,
        )
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        log_before = copy.deepcopy(rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state)
        with pytest.raises(ValueError, match="Inactive unit"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=blue,
                timestamp=_TS,
                current_time_s=60.0,
            )
        assert rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state == log_before
        assert events == []

        # Duplicate surrender rejected cleanly
        engine2, morale2, bus2, rng_mgr2, blue2, red2 = _make_surrender_pair()
        engine2.execute_surrender(
            morale_runtime=morale2,
            surrendering_unit=red2,
            capturing_unit=blue2,
            timestamp=_TS,
            current_time_s=60.0,
        )
        events2: list[Event] = []
        bus2.subscribe(Event, events2.append)
        morale_after = copy.deepcopy(rng_mgr2.get_stream(ModuleId.MORALE).bit_generator.state)
        log_after = copy.deepcopy(rng_mgr2.get_stream(ModuleId.LOGISTICS).bit_generator.state)
        state_after = copy.deepcopy(engine2.get_state())

        with pytest.raises(ValueError, match="Duplicate surrender"):
            engine2.execute_surrender(
                morale_runtime=morale2,
                surrendering_unit=red2,
                capturing_unit=blue2,
                timestamp=_TS,
                current_time_s=70.0,
            )
        assert engine2.get_state() == state_after
        assert rng_mgr2.get_stream(ModuleId.MORALE).bit_generator.state == morale_after
        assert rng_mgr2.get_stream(ModuleId.LOGISTICS).bit_generator.state == log_after
        assert events2 == []

    def test_commit_failure_rolls_back_all_owners_and_both_rng_streams(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        engine, morale, bus, rng_mgr, blue, red = _make_surrender_pair(
            blue_easting=1000.0,
            red_easting=1800.0,
        )
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        morale_rng = rng_mgr.get_stream(ModuleId.MORALE)
        log_rng = rng_mgr.get_stream(ModuleId.LOGISTICS)

        # Simulate stochastic pre-check draw on MORALE stream
        morale_rng_before = copy.deepcopy(morale_rng.bit_generator.state)
        morale_rng.random()
        log_rng_before = copy.deepcopy(log_rng.bit_generator.state)
        morale_state_before = copy.deepcopy(morale.get_state())
        rout_state_before = copy.deepcopy(morale.rout_engine.get_state())
        prisoner_state_before = copy.deepcopy(engine.get_state())
        red_speed_before = red.speed

        orig_commit = engine._commit_surrender_intake

        def _boom(_plan: Any) -> Any:
            raise RuntimeError("injected intake commit failure")

        monkeypatch.setattr(engine, "_commit_surrender_intake", _boom)
        with pytest.raises(RuntimeError, match="injected intake commit failure"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=blue,
                timestamp=_TS,
                current_time_s=60.0,
                morale_rng_rollback_state=morale_rng_before,
            )

        assert morale.get_state() == morale_state_before
        assert morale.rout_engine.get_state() == rout_state_before
        assert engine.get_state() == prisoner_state_before
        assert red.status is UnitStatus.ROUTING
        assert red.speed == red_speed_before
        assert morale_rng.bit_generator.state == morale_rng_before
        assert log_rng.bit_generator.state == log_rng_before
        assert events == []

        # Retry after clearing fault commits identically
        monkeypatch.setattr(engine, "_commit_surrender_intake", orig_commit)
        receipt = engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=60.0,
        )
        assert morale.states["red_1"] is MoraleState.SURRENDERED
        assert receipt.prisoner_group_id in engine.groups

    def test_subscriber_failure_surfaces_after_atomic_commit(self) -> None:
        engine, morale, bus, _rng_mgr, blue, red = _make_surrender_pair()
        seen: list[str] = []

        def _observer(ev: Event) -> None:
            seen.append(type(ev).__name__)
            assert morale.states["red_1"] is MoraleState.SURRENDERED
            assert red.status is UnitStatus.SURRENDERED

        def _failing(_ev: SurrenderEvent) -> None:
            raise RuntimeError("subscriber exploded")

        bus.subscribe(Event, _observer)
        bus.subscribe(SurrenderEvent, _failing)

        with pytest.raises(ExceptionGroup, match="surrender transaction subscriber failures"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=blue,
                timestamp=_TS,
                current_time_s=60.0,
            )
        assert "MoraleStateChangeEvent" in seen
        assert "SurrenderEvent" in seen
        assert "PrisonerCapturedEvent" in seen
        assert morale.states["red_1"] is MoraleState.SURRENDERED
        assert engine.total_prisoners() > 0

    def test_prevalidation_failure_restores_morale_rng_rollback_state(self) -> None:
        # 1. prepare_surrender failure (unit is BROKEN/ACTIVE, not ROUTED/ROUTING)
        engine, morale, bus, rng_mgr, blue, red = _make_surrender_pair(
            red_status=UnitStatus.ACTIVE,
            red_morale=MoraleState.BROKEN,
        )
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        morale_rng_before = copy.deepcopy(morale.rng.bit_generator.state)
        log_rng_before = copy.deepcopy(rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state)
        # Simulate caller having already drawn from MORALE RNG before deferring surrender
        _ = morale.rng.random()
        assert morale.rng.bit_generator.state != morale_rng_before

        with pytest.raises(ValueError, match="must be ROUTED/ROUTING"):
            engine.execute_surrender(
                morale_runtime=morale,
                surrendering_unit=red,
                capturing_unit=blue,
                timestamp=_TS,
                current_time_s=60.0,
                morale_rng_rollback_state=morale_rng_before,
            )
        assert morale.rng.bit_generator.state == morale_rng_before
        assert rng_mgr.get_stream(ModuleId.LOGISTICS).bit_generator.state == log_rng_before
        assert events == []

        # 2. unit_can_capture failure (captor beyond capture_radius_m)
        engine2, morale2, bus2, rng_mgr2, _blue2, red2 = _make_surrender_pair()
        far_blue = _unit("blue_far", "blue", easting=9000.0)
        events2: list[Event] = []
        bus2.subscribe(Event, events2.append)
        m2_before = copy.deepcopy(morale2.rng.bit_generator.state)
        l2_before = copy.deepcopy(rng_mgr2.get_stream(ModuleId.LOGISTICS).bit_generator.state)
        _ = morale2.rng.random()
        assert morale2.rng.bit_generator.state != m2_before

        with pytest.raises(ValueError, match="not an eligible captor"):
            engine2.execute_surrender(
                morale_runtime=morale2,
                surrendering_unit=red2,
                capturing_unit=far_blue,
                timestamp=_TS,
                current_time_s=60.0,
                morale_rng_rollback_state=m2_before,
            )
        assert morale2.rng.bit_generator.state == m2_before
        assert rng_mgr2.get_stream(ModuleId.LOGISTICS).bit_generator.state == l2_before
        assert events2 == []


# ---------------------------------------------------------------------------
# Processing, Guards, Class I, Escapes, Transfer, Evacuation, Release
# ---------------------------------------------------------------------------


class TestProcessing:
    def test_processing_starts(self) -> None:
        engine, _ = _make_engine()
        g = engine.capture("u1", 10, _POS, "red")
        engine.update(0.5)
        assert g.status == PrisonerStatus.PROCESSING

    def test_processing_completes(self) -> None:
        cfg = PrisonerConfig(processing_time_hours=2.0, base_escape_rate_per_hour=0.0)
        engine, _ = _make_engine(config=cfg)
        g = engine.capture("u1", 10, _POS, "red")
        engine.update(3.0)
        assert g.status == PrisonerStatus.HELD

    def test_processing_not_complete_early(self) -> None:
        cfg = PrisonerConfig(processing_time_hours=5.0, base_escape_rate_per_hour=0.0)
        engine, _ = _make_engine(config=cfg)
        g = engine.capture("u1", 10, _POS, "red")
        engine.update(2.0)
        assert g.status == PrisonerStatus.PROCESSING


class TestGuardsAndSupply:
    def test_guards_required(self) -> None:
        cfg = PrisonerConfig(guard_ratio=10)
        engine, _ = _make_engine(config=cfg)
        engine.capture("u1", 25, _POS, "red")
        assert engine.guards_required() == 3  # ceil(25/10)
        assert engine.guards_required_for_unit("u1") == 3

    def test_guards_zero_when_empty(self) -> None:
        engine, _ = _make_engine()
        assert engine.guards_required() == 0

    def test_guard_readiness_deduction_and_fatigue(self) -> None:
        cfg = PrisonerConfig(
            guard_ratio=5,
            base_escape_rate_per_hour=0.0,
            initial_escape_base_prob=0.0,
            guard_fatigue_per_hour=0.1,
        )
        engine, morale, _bus, _rng_mgr, blue, red = _make_surrender_pair(
            config=cfg,
            blue_crew=10,
            red_crew=12,
            red_kia=2,
        )
        assert engine.guard_readiness_factor(blue) == 1.0
        assert engine.available_combat_personnel(blue) == 10

        engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=60.0,
        )
        # 10 living prisoners at 1:5 => 2 guards assigned from 10 effective crew
        assert engine.guards_required_for_unit("blue_1") == 2
        assert engine.assigned_guards_for_unit(blue) == 2
        assert engine.available_combat_personnel(blue) == 8
        assert engine.guard_readiness_factor(blue) == pytest.approx(0.8)
        assert engine.guard_coverage_for_unit(blue) == pytest.approx(1.0)

        engine.update(2.0, units=[blue, red], timestamp=_TS)
        # 2 non-commander crew accrued 0.2 fatigue; commander stayed at 0.0
        commander = next(m for m in blue.personnel if m.role is CrewRole.COMMANDER)
        assert commander.fatigue == 0.0
        fatigued = [m for m in blue.personnel if m.fatigue > 0.0]
        assert len(fatigued) == 2
        assert all(m.fatigue == pytest.approx(0.2) for m in fatigued)

    def test_supply_consumption(self) -> None:
        engine, _ = _make_engine()
        engine.capture("u1", 10, _POS, "red")
        consumption = engine.supply_consumption_per_hour()
        assert consumption["ration_mre"] == pytest.approx(10 * 0.125)
        assert consumption["food_kg"] == pytest.approx(10 * 0.125 * 0.85)
        assert consumption["water_potable"] == pytest.approx(10 * 0.2375)
        assert consumption["water_liters"] == pytest.approx(10 * 0.2375)
        hot = engine.supply_consumption_per_hour(temperature_c=40.0)
        assert hot["water_potable"] == pytest.approx(10 * 0.2375 * 2.0)

    def test_class_i_stockpile_consumption_and_shortfall_event(self) -> None:
        cfg = PrisonerConfig(
            base_escape_rate_per_hour=0.0,
            initial_escape_base_prob=0.0,
        )
        engine, morale, bus, rng_mgr, blue, red = _make_surrender_pair(
            config=cfg,
            red_crew=10,
            red_kia=0,
        )
        stockpile = StockpileManager(bus, rng_mgr.get_stream(ModuleId.LOGISTICS))
        inv = SupplyInventory()
        inv.add(SupplyClass.CLASS_I, "ration_mre", 1.0)
        inv.add(SupplyClass.CLASS_I, "water_potable", 2.0)
        stockpile.register_unit_inventory(
            "blue_1",
            inv,
            {int(SupplyClass.CLASS_I): {"ration_mre": 20.0, "water_potable": 40.0}},
        )
        shortfall_events: list[PrisonerSupplyShortfallEvent] = []
        bus.subscribe(PrisonerSupplyShortfallEvent, shortfall_events.append)

        receipt = engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=0.0,
        )
        # 2 hours of 10 prisoners needs 2.5 MRE and 4.75 L water -> exceeds 1.0 / 2.0 stock
        engine.update(
            2.0,
            units=[blue, red],
            stockpile_manager=stockpile,
            timestamp=_TS,
        )
        group = engine.get_group(receipt.prisoner_group_id)
        assert stockpile.get_unit_inventory("blue_1").available(SupplyClass.CLASS_I, "ration_mre") == pytest.approx(0.0)
        assert stockpile.get_unit_inventory("blue_1").available(SupplyClass.CLASS_I, "water_potable") == pytest.approx(0.0)
        assert group.cumulative_ration_consumed == pytest.approx(1.0)
        assert group.cumulative_ration_shortfall == pytest.approx(1.5)
        assert group.cumulative_water_consumed == pytest.approx(2.0)
        assert group.cumulative_water_shortfall == pytest.approx(2.75)
        assert len(shortfall_events) == 1
        assert shortfall_events[0].ration_shortfall == pytest.approx(1.5)
        assert shortfall_events[0].water_shortfall == pytest.approx(2.75)


class TestEscapeTransferEvacuationRelease:
    def test_unguarded_prisoners_escape_faster_and_conserve_member_ids(self) -> None:
        cfg = PrisonerConfig(
            base_escape_rate_per_hour=0.08,
            guard_deficit_escape_multiplier=9.0,
            initial_escape_base_prob=0.0,
        )
        engine, morale, bus, _rng_mgr, blue, red = _make_surrender_pair(
            seed=99,
            config=cfg,
            red_crew=20,
            red_kia=0,
        )
        escaped_events: list[PrisonerEscapedEvent] = []
        bus.subscribe(PrisonerEscapedEvent, escaped_events.append)
        receipt = engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=0.0,
        )
        # Destroy captor so guard coverage drops to 0.0
        blue.status = UnitStatus.DESTROYED
        engine.update(4.0, units=[blue, red], timestamp=_TS)
        group = engine.get_group(receipt.prisoner_group_id)
        assert group.escaped_in_custody > 0
        assert group.count + group.escaped_in_custody == group.initial_count
        assert len(group.held_member_ids) == group.count
        assert len(group.escaped_member_ids) == group.escaped_in_custody
        assert set(group.held_member_ids) | set(group.escaped_member_ids) == set(receipt.captured_member_ids)
        assert len(escaped_events) >= 1
        assert escaped_events[0].guard_coverage == 0.0

    def test_custody_transfer_and_release_lifecycle(self) -> None:
        cfg = PrisonerConfig(base_escape_rate_per_hour=0.0, initial_escape_base_prob=0.0)
        engine, morale, bus, _rng_mgr, blue1, red = _make_surrender_pair(config=cfg)
        blue2 = _unit("blue_2", "blue", easting=1200.0)
        red_other = _unit("red_2", "red", easting=1200.0)

        transfers: list[PrisonerTransferredEvent] = []
        releases: list[PrisonerReleasedEvent] = []
        bus.subscribe(PrisonerTransferredEvent, transfers.append)
        bus.subscribe(PrisonerReleasedEvent, releases.append)

        receipt = engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue1,
            timestamp=_TS,
            current_time_s=10.0,
        )
        gid = receipt.prisoner_group_id

        # Wrong side and same holder rejected
        with pytest.raises(ValueError, match="side"):
            engine.transfer_custody(gid, red_other, timestamp=_TS)
        with pytest.raises(ValueError, match="already held"):
            engine.transfer_custody(gid, blue1, timestamp=_TS)

        # Valid transfer shifts guard burden from blue1 to blue2
        engine.transfer_custody(gid, blue2, timestamp=_TS)
        assert engine.guards_required_for_unit("blue_1") == 0
        assert engine.guards_required_for_unit("blue_2") == 1
        assert len(transfers) == 1
        assert transfers[0].transfer_kind == "custody_transfer"
        assert transfers[0].from_unit_id == "blue_1"
        assert transfers[0].destination_id == "blue_2"

        # Release transitions to RELEASED and frees guards
        released = engine.release(gid, reason="armistice_repatriation", timestamp=_TS)
        assert released == receipt.personnel_surrendered
        group = engine.get_group(gid)
        assert group.status == PrisonerStatus.RELEASED
        assert group.count == 0
        assert group.released_count == released
        assert engine.total_prisoners() == 0
        assert engine.guards_required() == 0
        assert len(releases) == 1
        assert releases[0].reason == "armistice_repatriation"

        # Duplicate release rejected
        with pytest.raises(ValueError, match="Cannot release"):
            engine.release(gid, reason="again", timestamp=_TS)

    def test_evacuate(self) -> None:
        cfg = PrisonerConfig(base_escape_rate_per_hour=0.0)
        engine, _ = _make_engine(config=cfg)
        g = engine.capture("u1", 10, _POS, "red")
        engine.update(3.0)
        engine.evacuate(g.group_id, "camp_1")
        assert g.status == PrisonerStatus.EVACUATED
        assert g.evacuation_destination_id == "camp_1"

    def test_evacuate_publishes_event(self) -> None:
        engine, bus = _make_engine()
        events: list[Event] = []
        bus.subscribe(PrisonerTransferredEvent, events.append)
        g = engine.capture("u1", 10, _POS, "red")
        engine.evacuate(g.group_id, "camp_1", timestamp=_TS)
        assert len(events) == 1
        assert events[0].destination_id == "camp_1"
        assert events[0].transfer_kind == "evacuation"

    def test_evacuated_not_counted_in_tactical_total(self) -> None:
        engine, _ = _make_engine()
        g = engine.capture("u1", 10, _POS, "red")
        engine.evacuate(g.group_id, "camp_1")
        assert engine.total_prisoners() == 0
        assert engine.total_evacuated_prisoners() == 10


# ---------------------------------------------------------------------------
# State protocol & TYPED_ATOMIC cross-validation
# ---------------------------------------------------------------------------


class TestStateProtocol:
    def test_state_round_trip(self) -> None:
        cfg = PrisonerConfig(base_escape_rate_per_hour=0.0)
        engine, _ = _make_engine(config=cfg)
        engine.capture("u1", 10, _POS, "red")
        engine.update(1.0)

        state = engine.get_state()
        assert state["schema_version"] == 2
        engine2, _ = _make_engine(config=cfg)
        engine2.set_state(state)
        assert engine2.get_state() == state

    def test_runtime_owned_cross_validation_rejects_corrupt_state_atomically(self) -> None:
        engine, morale, _bus, _rng_mgr, blue, red = _make_surrender_pair()
        engine.execute_surrender(
            morale_runtime=morale,
            surrendering_unit=red,
            capturing_unit=blue,
            timestamp=_TS,
            current_time_s=60.0,
        )
        valid = engine.get_state()
        units = {"blue_1": blue, "red_1": red}

        # Valid staging succeeds
        plan = engine.stage_state(
            valid,
            expected_units=units,
            expected_morale_records=morale.records,
            expected_elapsed_s=60.0,
        )
        engine.commit_state(plan)
        assert engine.get_state() == valid

        # Tamper: personnel conservation mismatch
        bad_conservation = copy.deepcopy(valid)
        gid = next(iter(bad_conservation["groups"]))
        bad_conservation["groups"][gid]["count"] += 1
        with pytest.raises(ValueError, match="conservation"):
            engine.stage_state(
                bad_conservation,
                expected_units=units,
                expected_morale_records=morale.records,
                expected_elapsed_s=60.0,
            )

        # Tamper: unknown captor
        bad_captor = copy.deepcopy(valid)
        bad_captor["surrender_records"]["red_1"]["capturing_unit_id"] = "ghost_unit"
        bad_captor["groups"][gid]["capturing_unit_id"] = "ghost_unit"
        with pytest.raises(ValueError, match="unknown capturing unit"):
            engine.stage_state(
                bad_captor,
                expected_units=units,
                expected_morale_records=morale.records,
                expected_elapsed_s=60.0,
            )

        # Live state remained completely untouched after rejected stage calls
        assert engine.get_state() == valid
