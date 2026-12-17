"""Unit tests for Phase 119 / REM-032 typed population and guerrilla concealment owners."""

from __future__ import annotations

import copy
import math
from datetime import datetime, timezone

import pytest

from stochastic_warfare.combat.concealment import (
    ConcealmentState,
    GuerrillaBlendFailedEvent,
    GuerrillaConcealedEvent,
    GuerrillaConcealmentConfig,
    GuerrillaConcealmentManager,
    GuerrillaDiscoveredEvent,
    GuerrillaDispersedEvent,
    GuerrillaReEmergedEvent,
    is_guerrilla_unit_type,
)
from stochastic_warfare.combat.unconventional import UnconventionalWarfareEngine
from stochastic_warfare.core.events import Event, EventBus
from stochastic_warfare.core.rng import RNGManager
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.entities.unit_classes.ground import GroundUnit
from stochastic_warfare.entities.personnel import CrewMember, CrewRole, InjuryState, SkillLevel
from stochastic_warfare.terrain.population import (
    Disposition,
    PopulationManager,
    PopulationScenarioConfig,
    PopulationZoneConfig,
)

T0 = datetime(2024, 6, 15, 12, 0, tzinfo=timezone.utc)


def _make_unit(
    entity_id: str,
    *,
    side: str = "red",
    unit_type: str = "insurgent_squad",
    easting: float = 5000.0,
    northing: float = 5000.0,
    personnel_count: int = 10,
    wounded_count: int = 0,
    kia_count: int = 0,
    speed: float = 4.0,
    domain: Domain = Domain.GROUND,
) -> GroundUnit:
    members: list[CrewMember] = []
    for idx in range(personnel_count):
        if idx < kia_count:
            injury = InjuryState.KIA
        elif idx < kia_count + wounded_count:
            injury = InjuryState.SERIOUS_WOUND
        else:
            injury = InjuryState.HEALTHY
        members.append(
            CrewMember(
                member_id=f"{entity_id}_m{idx}",
                role=CrewRole.RIFLEMAN,
                skill=SkillLevel.TRAINED,
                experience=0.5,
                injury=injury,
            )
        )
    unit = GroundUnit(
        entity_id=entity_id,
        position=Position(easting, northing, 0.0),
        name=entity_id,
        side=side,
        domain=domain,
        status=UnitStatus.ACTIVE,
        unit_type=unit_type,
        personnel=members,
        speed=speed,
        max_speed=10.0,
    )
    return unit


def _make_urban_population(
    *,
    city_density: float = 2000.0,
    base_density: float = 0.0,
    disposition: str = "NEUTRAL",
    sympathetic_side: str | None = None,
) -> PopulationManager:
    cfg = PopulationScenarioConfig(
        cell_size_m=200.0,
        base_density_per_km2=base_density,
        zones=(
            PopulationZoneConfig(
                zone_id="city_center",
                name="City Center",
                center=(5000.0, 5000.0),
                radius_m=1000.0,
                density_per_km2=city_density,
                disposition=disposition,
                sympathetic_side=sympathetic_side,
            ),
        ),
    )
    return PopulationManager.from_scenario_config(
        cfg,
        width_m=10_000.0,
        height_m=10_000.0,
        default_cell_size_m=200.0,
    )


class _FailingEventBus(EventBus):
    """EventBus that raises on publish to verify rollback atomicity."""

    def __init__(self, fail_on_types: tuple[type[Event], ...]) -> None:
        super().__init__()
        self._fail_on_types = fail_on_types
        self.published: list[Event] = []

    def publish(self, event: Event) -> None:
        if isinstance(event, self._fail_on_types):
            raise RuntimeError(f"Injected bus failure on {type(event).__name__}")
        self.published.append(event)
        super().publish(event)


# ---------------------------------------------------------------------------
# PopulationManager & PopulationScenarioConfig tests
# ---------------------------------------------------------------------------


class TestPopulationBoundary:
    def test_zone_config_strict_geometry_validation(self) -> None:
        # Both circle and polygon rejected
        with pytest.raises(ValueError, match="not both or neither"):
            PopulationZoneConfig(
                zone_id="bad_both",
                center=(1000.0, 1000.0),
                radius_m=500.0,
                boundary=((0.0, 0.0), (500.0, 0.0), (500.0, 500.0)),
                density_per_km2=1000.0,
            )
        # Neither circle nor polygon rejected
        with pytest.raises(ValueError, match="not both or neither"):
            PopulationZoneConfig(zone_id="bad_none", density_per_km2=1000.0)
        # Self-intersecting bowtie polygon rejected
        with pytest.raises(ValueError, match="valid polygon"):
            PopulationZoneConfig(
                zone_id="bad_bowtie",
                boundary=((0.0, 0.0), (1000.0, 1000.0), (1000.0, 0.0), (0.0, 1000.0)),
                density_per_km2=1000.0,
            )
        # Duplicate zone IDs rejected
        with pytest.raises(ValueError, match="duplicate population zone_id"):
            PopulationScenarioConfig(
                zones=(
                    PopulationZoneConfig(
                        zone_id="dup",
                        center=(1000.0, 1000.0),
                        radius_m=300.0,
                        density_per_km2=500.0,
                    ),
                    PopulationZoneConfig(
                        zone_id="dup",
                        center=(2000.0, 2000.0),
                        radius_m=300.0,
                        density_per_km2=800.0,
                    ),
                )
            )
        # Extra field rejected
        with pytest.raises(ValueError):
            PopulationScenarioConfig.model_validate({"unknown_key": 1})

    def test_circular_polygon_subcell_and_oob_zero_density(self) -> None:
        cfg = PopulationScenarioConfig(
            cell_size_m=500.0,
            base_density_per_km2=25.0,
            zones=(
                PopulationZoneConfig(
                    zone_id="tiny_hamlet",
                    center=(1010.0, 1010.0),
                    radius_m=40.0,  # smaller than 500m cell -> anti-aliased to center cell
                    density_per_km2=600.0,
                    disposition="HOSTILE",
                    sympathetic_side="red",
                ),
                PopulationZoneConfig(
                    zone_id="poly_district",
                    boundary=((4000.0, 4000.0), (6000.0, 4000.0), (6000.0, 6000.0), (4000.0, 6000.0)),
                    density_per_km2=1800.0,
                    disposition="FRIENDLY",
                ),
            ),
        )
        pop = PopulationManager.from_scenario_config(
            cfg,
            width_m=10_000.0,
            height_m=10_000.0,
            default_cell_size_m=500.0,
        )
        # Sub-cell hamlet is preserved
        hamlet_q = pop.query_at(Position(1010.0, 1010.0, 0.0))
        assert hamlet_q.in_bounds is True
        assert hamlet_q.density_per_km2 == pytest.approx(600.0)
        assert hamlet_q.region_id == "tiny_hamlet"
        assert hamlet_q.disposition is Disposition.HOSTILE
        assert hamlet_q.sympathetic_side == "red"
        assert pop.is_populated_at(Position(1010.0, 1010.0, 0.0), min_density_per_km2=300.0)

        # Polygon district
        poly_q = pop.query_at(Position(5000.0, 5000.0, 0.0))
        assert poly_q.density_per_km2 == pytest.approx(1800.0)
        assert poly_q.region_id == "poly_district"
        assert poly_q.disposition is Disposition.FRIENDLY

        # Rural background
        rural_q = pop.query_at(Position(8000.0, 8000.0, 0.0))
        assert rural_q.in_bounds is True
        assert rural_q.density_per_km2 == pytest.approx(25.0)
        assert rural_q.region_id is None
        assert rural_q.disposition is Disposition.NEUTRAL
        assert not pop.is_populated_at(Position(8000.0, 8000.0, 0.0))

        # Strictly out-of-bounds returns 0.0 (never clamps edge urban density)
        for oob in (Position(-1.0, 5000.0, 0.0), Position(10_001.0, 5000.0, 0.0)):
            assert not pop.contains(oob)
            assert pop.density_at(oob) == 0.0
            oob_q = pop.query_at(oob)
            assert oob_q.in_bounds is False
            assert oob_q.density_per_km2 == 0.0
            assert oob_q.region_id is None

    def test_population_manager_typed_atomic_stage_commit_and_tamper_rejection(self) -> None:
        pop = _make_urban_population(city_density=2000.0, disposition="NEUTRAL", sympathetic_side="red")
        baseline = pop.get_state()

        # Runtime disposition shift round-trips when grid/boundary match
        pop.shift_disposition("city_center", Disposition.FRIENDLY)
        shifted = pop.get_state()
        pop.shift_disposition("city_center", Disposition.HOSTILE)
        pop.set_state(shifted, expected_sides={"blue", "red"}, require_matching_grid=True)
        assert pop.disposition_at(Position(5000.0, 5000.0, 0.0)) is Disposition.FRIENDLY

        # Tamper density cell -> rejected atomically without mutating live disposition
        tampered_density = copy.deepcopy(baseline)
        tampered_density["density"][0][0] = 9999.0
        with pytest.raises(ValueError, match="disagrees with the scenario-loaded"):
            pop.set_state(tampered_density, expected_sides={"blue", "red"}, require_matching_grid=True)
        assert pop.disposition_at(Position(5000.0, 5000.0, 0.0)) is Disposition.FRIENDLY

        # Tamper polygon boundary -> rejected atomically
        tampered_boundary = copy.deepcopy(baseline)
        tampered_boundary["regions"][0]["boundary"][0][0] += 100.0
        with pytest.raises(ValueError, match="geometry or sympathetic_side"):
            pop.set_state(tampered_boundary, expected_sides={"blue", "red"}, require_matching_grid=True)

        # Tamper sympathetic_side -> rejected
        tampered_side = copy.deepcopy(baseline)
        tampered_side["regions"][0]["sympathetic_side"] = "ghost_side"
        with pytest.raises(ValueError, match="unknown scenario side"):
            pop.set_state(tampered_side, expected_sides={"blue", "red"}, require_matching_grid=True)


# ---------------------------------------------------------------------------
# GuerrillaConcealmentConfig & Probability / Hazard Math tests
# ---------------------------------------------------------------------------


class TestConcealmentMathAndConfig:
    def test_config_strict_validation_and_fingerprint(self) -> None:
        default_cfg = GuerrillaConcealmentConfig()
        assert default_cfg.enabled is False
        assert len(default_cfg.config_fingerprint()) == 64

        with pytest.raises(ValueError, match="saturation_population_density_per_km2"):
            GuerrillaConcealmentConfig(
                min_population_density_per_km2=1000.0,
                saturation_population_density_per_km2=1000.0,
            )
        with pytest.raises(ValueError, match="max_concealment_duration_s"):
            GuerrillaConcealmentConfig(
                min_concealment_duration_s=1200.0,
                max_concealment_duration_s=600.0,
            )
        with pytest.raises(ValueError):
            GuerrillaConcealmentConfig.model_validate({"enabled": "true"})
        with pytest.raises(ValueError):
            GuerrillaConcealmentConfig(dispersal_casualty_threshold=0.0)
        with pytest.raises(ValueError):
            GuerrillaConcealmentConfig(max_concealment_cycles=0)
        with pytest.raises(ValueError):
            GuerrillaConcealmentConfig.model_validate({"unexpected": 1})

        assert is_guerrilla_unit_type("insurgent_squad")
        assert is_guerrilla_unit_type("local_militia_platoon")
        assert is_guerrilla_unit_type("guerrilla_cell")
        assert not is_guerrilla_unit_type("us_rifle_squad")

    def test_blend_probability_un_density_ramp_and_disposition(self) -> None:
        rng = RNGManager(master_seed=119)
        mgr = GuerrillaConcealmentManager(
            EventBus(),
            rng.get_stream(ModuleId.COMBAT),
            population_rng=rng.get_stream(ModuleId.POPULATION),
            config=GuerrillaConcealmentConfig(enabled=True),
        )
        # Below 300/km² -> 0.0
        pop_low = _make_urban_population(city_density=299.9)
        assert mgr.compute_blend_probability(
            unit_side="red",
            population_query=pop_low.query_at(Position(5000.0, 5000.0, 0.0)),
        ) == 0.0

        # Exactly 300/km² (UN semi-dense threshold) -> 0.5 * 0.70 * 1.0 = 0.35
        pop_min = _make_urban_population(city_density=300.0, disposition="NEUTRAL")
        assert mgr.compute_blend_probability(
            unit_side="red",
            population_query=pop_min.query_at(Position(5000.0, 5000.0, 0.0)),
        ) == pytest.approx(0.35)

        # Saturation >= 1500/km² (UN urban core) -> 1.0 * 0.70 * disposition_mult
        pop_neutral = _make_urban_population(city_density=1500.0, disposition="NEUTRAL")
        pop_friendly = _make_urban_population(city_density=2500.0, disposition="FRIENDLY")
        pop_hostile = _make_urban_population(city_density=2500.0, disposition="HOSTILE")
        p_neutral = mgr.compute_blend_probability(
            unit_side="red",
            population_query=pop_neutral.query_at(Position(5000.0, 5000.0, 0.0)),
        )
        p_friendly = mgr.compute_blend_probability(
            unit_side="red",
            population_query=pop_friendly.query_at(Position(5000.0, 5000.0, 0.0)),
        )
        p_hostile = mgr.compute_blend_probability(
            unit_side="red",
            population_query=pop_hostile.query_at(Position(5000.0, 5000.0, 0.0)),
        )
        assert p_neutral == pytest.approx(0.70)
        assert p_friendly == pytest.approx(0.49)
        assert p_hostile == pytest.approx(0.805)
        assert p_friendly < p_neutral < p_hostile

        # sympathetic_side overrides disposition for both red (sympathetic) and blue (unsympathetic)
        pop_symp_red = _make_urban_population(
            city_density=2000.0,
            disposition="FRIENDLY",
            sympathetic_side="red",
        )
        q_symp = pop_symp_red.query_at(Position(5000.0, 5000.0, 0.0))
        assert mgr.compute_blend_probability(unit_side="red", population_query=q_symp) == pytest.approx(0.805)
        assert mgr.compute_blend_probability(unit_side="blue", population_query=q_symp) == pytest.approx(0.49)

    def test_screening_hazard_exact_tick_size_invariance(self) -> None:
        """Koopman-Washburn exponential hazard yields identical 1h survival across 5s vs 3600s ticks."""
        rng = RNGManager(master_seed=119)
        mgr = GuerrillaConcealmentManager(
            EventBus(),
            rng.get_stream(ModuleId.COMBAT),
            population_rng=rng.get_stream(ModuleId.POPULATION),
            config=GuerrillaConcealmentConfig(enabled=True),
        )
        pop = _make_urban_population(city_density=1500.0, disposition="FRIENDLY")
        q = pop.query_at(Position(5000.0, 5000.0, 0.0))
        lam = mgr.compute_screening_hazard_per_hour(
            guerrilla_side="red",
            discovering_side="blue",
            screening_force_count=24,
            population_query=q,
        )
        assert lam > 0.0
        p_one_hour = -math.expm1(-lam * 1.0)
        p_5s = -math.expm1(-lam * (5.0 / 3600.0))
        p_720_steps = 1.0 - (1.0 - p_5s) ** 720
        assert p_720_steps == pytest.approx(p_one_hour, rel=1e-12, abs=1e-12)


# ---------------------------------------------------------------------------
# Lifecycle & Atomicity tests
# ---------------------------------------------------------------------------


class TestConcealmentLifecycleAndAtomicity:
    def test_blend_re_emerge_discovery_dispersal_and_rng_isolation(self) -> None:
        bus = EventBus()
        events: list[Event] = []
        bus.subscribe(Event, events.append)
        rng = RNGManager(master_seed=777)
        combat_rng = rng.get_stream(ModuleId.COMBAT)
        pop_rng = rng.get_stream(ModuleId.POPULATION)
        morale_rng = rng.get_stream(ModuleId.MORALE)

        cfg = GuerrillaConcealmentConfig(
            enabled=True,
            base_blend_probability=1.0,
            min_concealment_duration_s=600.0,
            max_concealment_duration_s=600.0,
            re_emergence_safe_enemy_distance_m=1500.0,
            screening_radius_m=500.0,
            screening_base_hazard_per_hour=50.0,  # guarantee fast discovery when screened
            discovery_exposure_duration_s=120.0,
            re_emergence_blend_cooldown_s=300.0,
            discovery_blend_cooldown_s=300.0,
            max_concealment_cycles=2,
            dispersal_casualty_threshold=0.70,
        )
        uw = UnconventionalWarfareEngine(
            bus,
            combat_rng,
            config_concealment=cfg,
            population_rng=pop_rng,
        )
        pop = _make_urban_population(city_density=2000.0, disposition="NEUTRAL")
        guerrilla = _make_unit("g1", side="red", easting=5000.0, northing=5000.0, personnel_count=10, wounded_count=4)
        blue_far = _make_unit("b_far", side="blue", unit_type="us_rifle_squad", easting=8000.0, northing=5000.0)

        # 1. Blend succeeds (consumes COMBAT RNG only; POPULATION & MORALE untouched)
        pop_before = copy.deepcopy(pop_rng.bit_generator.state)
        morale_before = copy.deepcopy(morale_rng.bit_generator.state)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)

        outcome = uw.attempt_guerrilla_blend(
            guerrilla,
            population_manager=pop,
            elapsed_s=100.0,
            timestamp=T0,
        )
        assert outcome.blended is True
        assert outcome.state is ConcealmentState.CONCEALED
        assert guerrilla.status is UnitStatus.ACTIVE
        assert guerrilla.speed == 0.0
        assert combat_rng.bit_generator.state != combat_before
        assert pop_rng.bit_generator.state == pop_before
        assert morale_rng.bit_generator.state == morale_before
        assert isinstance(events[-1], GuerrillaConcealedEvent)

        # 2. Same-tick update does not re-emerge prematurely; after 600s with enemy >1500m -> RE_EMERGED
        assert uw.update_concealment(
            dt_seconds=5.0,
            elapsed_s=100.0,
            timestamp=T0,
            units_by_side={"red": [guerrilla], "blue": [blue_far]},
            population_manager=pop,
        ) == []
        transitioned = uw.update_concealment(
            dt_seconds=600.0,
            elapsed_s=700.0,
            timestamp=T0,
            units_by_side={"red": [guerrilla], "blue": [blue_far]},
            population_manager=pop,
        )
        assert len(transitioned) == 1
        assert transitioned[0].state is ConcealmentState.RE_EMERGED
        assert not uw.is_unit_concealed("g1")
        assert isinstance(events[-1], GuerrillaReEmergedEvent)

        # 3. Cooldown blocks immediate re-blend before t=1000s
        cooldown_outcome = uw.attempt_guerrilla_blend(
            guerrilla,
            population_manager=pop,
            elapsed_s=850.0,
            timestamp=T0,
        )
        assert cooldown_outcome.blended is False
        assert cooldown_outcome.reason == "cooldown_active"

        # 4. Cycle 2 blend at t=1000s, then COIN screening discovery consumes POPULATION RNG only
        outcome2 = uw.attempt_guerrilla_blend(
            guerrilla,
            population_manager=pop,
            elapsed_s=1000.0,
            timestamp=T0,
        )
        assert outcome2.blended is True
        assert outcome2.record is not None and outcome2.record.concealment_cycles == 2

        blue_cordon = _make_unit("b_cordon", side="blue", unit_type="us_rifle_squad", easting=5050.0, northing=5000.0, personnel_count=20)
        combat_before_disc = copy.deepcopy(combat_rng.bit_generator.state)
        pop_before_disc = copy.deepcopy(pop_rng.bit_generator.state)
        disc_recs = uw.update_concealment(
            dt_seconds=300.0,
            elapsed_s=1300.0,
            timestamp=T0,
            units_by_side={"red": [guerrilla], "blue": [blue_cordon]},
            population_manager=pop,
        )
        assert len(disc_recs) == 1
        assert disc_recs[0].state is ConcealmentState.DISCOVERED
        assert combat_rng.bit_generator.state == combat_before_disc
        assert pop_rng.bit_generator.state != pop_before_disc
        assert uw.is_unit_post_discovery_exposed("g1", 1350.0) is True
        assert uw.is_unit_post_discovery_exposed("g1", 1420.0) is False
        assert isinstance(events[-1], GuerrillaDiscoveredEvent)
        assert events[-1].discovering_side == "blue"
        assert events[-1].discovering_unit_ids == ("b_cordon",)

        # 5. max_concealment_cycles=2 blocks cycle 3 even after cooldown
        max_outcome = uw.attempt_guerrilla_blend(
            guerrilla,
            population_manager=pop,
            elapsed_s=2000.0,
            timestamp=T0,
        )
        assert max_outcome.blended is False
        assert max_outcome.reason == "max_cycles_reached"

        # 6. Catastrophic casualty dispersal on a fresh guerrilla unit
        g2 = _make_unit("g2", side="red", easting=5000.0, northing=5000.0, personnel_count=10, kia_count=8)
        assert uw.attempt_guerrilla_blend(
            g2,
            population_manager=pop,
            elapsed_s=2100.0,
            timestamp=T0,
        ).blended is True
        disp_recs = uw.update_concealment(
            dt_seconds=600.0,
            elapsed_s=2700.0,
            timestamp=T0,
            units_by_side={"red": [g2], "blue": [blue_far]},
            population_manager=pop,
        )
        assert len(disp_recs) == 1
        assert disp_recs[0].state is ConcealmentState.DISPERSED
        assert uw.is_unit_dispersed("g2") is True
        assert uw.is_unit_combat_excluded("g2") is True
        assert g2.status is UnitStatus.ACTIVE
        assert isinstance(events[-1], GuerrillaDispersedEvent)
        assert events[-1].reason == "catastrophic_dispersal"

    def test_discovered_then_failed_blend_round_trips_checkpoint_cleanly(self) -> None:
        """Regression test: a DISCOVERED unit that later fails a blend must pass stage_state."""
        bus = EventBus()
        rng = RNGManager(master_seed=123)
        cfg = GuerrillaConcealmentConfig(
            enabled=True,
            base_blend_probability=1.0,
            min_concealment_duration_s=600.0,
            max_concealment_duration_s=600.0,
            screening_base_hazard_per_hour=50.0,
            discovery_exposure_duration_s=120.0,
            discovery_blend_cooldown_s=300.0,
            max_concealment_cycles=3,
        )
        uw = UnconventionalWarfareEngine(
            bus,
            rng.get_stream(ModuleId.COMBAT),
            config_concealment=cfg,
            population_rng=rng.get_stream(ModuleId.POPULATION),
        )
        pop = _make_urban_population(city_density=2000.0)
        g1 = _make_unit("g1", side="red", easting=5000.0, northing=5000.0)
        b1 = _make_unit("b1", side="blue", unit_type="us_rifle_squad", easting=5020.0, northing=5000.0, personnel_count=20)
        assert uw.attempt_guerrilla_blend(g1, population_manager=pop, elapsed_s=100.0, timestamp=T0).blended is True
        uw.update_concealment(
            dt_seconds=300.0,
            elapsed_s=400.0,
            timestamp=T0,
            units_by_side={"red": [g1], "blue": [b1]},
            population_manager=pop,
        )
        assert uw.unit_concealment_state("g1") is ConcealmentState.DISCOVERED
        # Move guerrilla to unpopulated area and attempt blend after cooldown (t=800 > 700, > exposure 520)
        g1.position = Position(9000.0, 9000.0, 0.0)
        fail_out = uw.attempt_guerrilla_blend(g1, population_manager=pop, elapsed_s=800.0, timestamp=T0)
        assert fail_out.blended is False
        assert fail_out.reason == "below_density_threshold"
        # Snapshot must pass strict stage_state validation
        state = uw.get_state()
        uw.set_state(
            state,
            expected_units={"g1": g1, "b1": b1},
            expected_morale_state_names={"g1": "STEADY", "b1": "STEADY"},
            expected_elapsed_s=800.0,
            population_manager=pop,
        )
        assert uw.get_state() == state

    def test_event_bus_failure_rolls_back_records_speed_and_rng_atomically(self) -> None:
        rng = RNGManager(master_seed=999)
        combat_rng = rng.get_stream(ModuleId.COMBAT)
        pop_rng = rng.get_stream(ModuleId.POPULATION)
        pop = _make_urban_population(city_density=2000.0)
        cfg = GuerrillaConcealmentConfig(
            enabled=True,
            base_blend_probability=1.0,
            min_concealment_duration_s=600.0,
            max_concealment_duration_s=600.0,
            screening_base_hazard_per_hour=50.0,
        )

        # 1. Rollback on GuerrillaConcealedEvent failure
        fail_bus = _FailingEventBus((GuerrillaConcealedEvent,))
        mgr = GuerrillaConcealmentManager(
            fail_bus,
            combat_rng,
            population_rng=pop_rng,
            config=cfg,
        )
        g1 = _make_unit("g1", side="red", easting=5000.0, northing=5000.0, speed=4.5)
        combat_before = copy.deepcopy(combat_rng.bit_generator.state)
        with pytest.raises(RuntimeError, match="GuerrillaConcealedEvent"):
            mgr.attempt_blend(g1, population_manager=pop, elapsed_s=50.0, timestamp=T0)
        assert mgr.record_for("g1") is None
        assert g1.speed == pytest.approx(4.5)
        assert combat_rng.bit_generator.state == combat_before

        # 2. Rollback on GuerrillaBlendFailedEvent (below density)
        fail_bus2 = _FailingEventBus((GuerrillaBlendFailedEvent,))
        mgr2 = GuerrillaConcealmentManager(fail_bus2, combat_rng, population_rng=pop_rng, config=cfg)
        g_rural = _make_unit("g_rural", side="red", easting=9000.0, northing=9000.0)
        with pytest.raises(RuntimeError, match="GuerrillaBlendFailedEvent"):
            mgr2.attempt_blend(g_rural, population_manager=pop, elapsed_s=50.0, timestamp=T0)
        assert mgr2.record_for("g_rural") is None

        # 3. Rollback on GuerrillaDiscoveredEvent failure (POPULATION RNG restored!)
        fail_bus3 = _FailingEventBus((GuerrillaDiscoveredEvent, GuerrillaReEmergedEvent))
        mgr3 = GuerrillaConcealmentManager(fail_bus3, combat_rng, population_rng=pop_rng, config=cfg)
        g3 = _make_unit("g3", side="red", easting=5000.0, northing=5000.0)
        b3 = _make_unit("b3", side="blue", unit_type="us_rifle_squad", easting=5010.0, northing=5000.0, personnel_count=20)
        assert mgr3.attempt_blend(g3, population_manager=pop, elapsed_s=100.0, timestamp=T0).blended is True
        rec_before = mgr3.record_for("g3")
        pop_before = copy.deepcopy(pop_rng.bit_generator.state)
        with pytest.raises(RuntimeError, match="GuerrillaDiscoveredEvent"):
            mgr3.update(
                dt_seconds=300.0,
                elapsed_s=400.0,
                timestamp=T0,
                units_by_side={"red": [g3], "blue": [b3]},
                population_manager=pop,
            )
        assert mgr3.record_for("g3") == rec_before
        assert pop_rng.bit_generator.state == pop_before

        # 4. Rollback on GuerrillaReEmergedEvent failure
        b_far = _make_unit("b_far", side="blue", unit_type="us_rifle_squad", easting=9000.0, northing=9000.0)
        with pytest.raises(RuntimeError, match="GuerrillaReEmergedEvent"):
            mgr3.update(
                dt_seconds=600.0,
                elapsed_s=700.0,
                timestamp=T0,
                units_by_side={"red": [g3], "blue": [b_far]},
                population_manager=pop,
            )
        assert mgr3.record_for("g3") == rec_before
