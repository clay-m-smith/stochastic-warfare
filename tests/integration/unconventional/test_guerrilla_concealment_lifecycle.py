"""Production integration tests for Phase 119 / REM-032 guerrilla concealment lifecycle.

Every behavioral assertion runs through ``SimulationRuntimeFactory.prepare_config``
-> ``PreparedScenario.build`` -> ``RuntimeSession``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.combat.concealment import (
    ConcealmentState,
    GuerrillaConcealmentConfig,
    UnconventionalScenarioConfig,
)
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.calibration import CalibrationSchema
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.force_builder import InitialUnitConfig
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    ObjectiveConfig,
    SideConfig,
    TerrainConfig,
    TickResolutionConfig,
    VictoryConditionConfig,
)
from stochastic_warfare.core.types import Position
from stochastic_warfare.simulation.victory import ObjectiveState, VictoryEvaluator
from stochastic_warfare.terrain.population import (
    PopulationManager,
    PopulationScenarioConfig,
    PopulationZoneConfig,
)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "data"
VARIANT_ID = "concealment-prod-default"


def _make_coin_config(
    *,
    concealment_enabled: bool = True,
    guerrilla_pos: tuple[float, float] = (5_000.0, 5_000.0),
    blue_pos: tuple[float, float] = (5_000.0, 4_900.0),
    blue_squad_count: int = 3,
    extra_red_overt_pos: tuple[float, float] | None = None,
    enable_fow: bool = True,
    base_blend_probability: float = 1.0,
    disengage_threshold: float = 0.05,
    min_concealment_duration_s: float = 15.0,
    max_concealment_duration_s: float = 15.0,
    re_emergence_safe_enemy_distance_m: float = 1_500.0,
    screening_radius_m: float = 500.0,
    screening_base_hazard_per_hour: float = 0.0,
    discovery_exposure_duration_s: float = 120.0,
    dispersal_casualty_threshold: float = 0.90,
    tick_s: float = 5.0,
    operational_s: float = 5.0,
    strategic_s: float = 5.0,
    with_population: bool = True,
    enable_unconventional_warfare: bool = True,
    city_density: float = 2_000.0,
    city_disposition: str = "NEUTRAL",
    sympathetic_side: str | None = None,
    morale_degrade_rate_modifier: float = 0.0,
) -> CampaignScenarioConfig:
    # Align blue squads due south of guerrilla so heading=0 (north) boresights sensors
    offsets = [(0.0, 0.0), (-5.0, 0.0), (5.0, 0.0), (0.0, 10.0)]
    blue_units = [
        InitialUnitConfig(
            unit_type="us_rifle_squad",
            count=1,
            position=[blue_pos[0] + dx, blue_pos[1] + dy],
        )
        for dx, dy in offsets[: max(1, min(blue_squad_count, len(offsets)))]
    ]
    red_units = [
        InitialUnitConfig(
            unit_type="insurgent_squad",
            count=1,
            position=[guerrilla_pos[0], guerrilla_pos[1]],
        ),
    ]
    if extra_red_overt_pos is not None:
        red_units.append(
            InitialUnitConfig(
                unit_type="us_rifle_squad",
                count=1,
                position=[extra_red_overt_pos[0], extra_red_overt_pos[1]],
            )
        )
    pop_cfg = (
        PopulationScenarioConfig(
            cell_size_m=200.0,
            base_density_per_km2=0.0,
            zones=(
                PopulationZoneConfig(
                    zone_id="urban_core",
                    name="Urban Core",
                    center=(5_000.0, 5_000.0),
                    radius_m=1_200.0,
                    density_per_km2=city_density,
                    disposition=city_disposition,
                    sympathetic_side=sympathetic_side,
                ),
            ),
        )
        if with_population
        else None
    )
    return CampaignScenarioConfig(
        name="Phase 119 Guerrilla Concealment COIN Proof",
        date="2024-06-15T12:00:00Z",
        duration_hours=6.0,
        latitude=33.3,
        longitude=44.4,
        era="modern",
        tick_duration_seconds=tick_s,
        tick_resolution=TickResolutionConfig(
            strategic_s=strategic_s,
            operational_s=operational_s,
            tactical_s=tick_s,
        ),
        terrain=TerrainConfig(
            width_m=15_000.0,
            height_m=15_000.0,
            cell_size_m=150.0,
            terrain_type="flat_desert",
        ),
        population=pop_cfg,
        unconventional=UnconventionalScenarioConfig(
            concealment=GuerrillaConcealmentConfig(
                enabled=concealment_enabled,
                disengage_threshold=disengage_threshold,
                base_blend_probability=base_blend_probability,
                min_concealment_duration_s=min_concealment_duration_s,
                max_concealment_duration_s=max_concealment_duration_s,
                re_emergence_safe_enemy_distance_m=re_emergence_safe_enemy_distance_m,
                screening_radius_m=screening_radius_m,
                screening_base_hazard_per_hour=screening_base_hazard_per_hour,
                discovery_exposure_duration_s=discovery_exposure_duration_s,
                dispersal_casualty_threshold=dispersal_casualty_threshold,
            )
        ),
        sides=[
            SideConfig(
                side="blue",
                units=blue_units,
                experience_level=0.85,
                morale_initial="STEADY",
            ),
            SideConfig(
                side="red",
                units=red_units,
                experience_level=0.5,
                morale_initial="STEADY",
            ),
        ],
        objectives=[
            ObjectiveConfig(
                objective_id="urban_obj",
                position=[5_000.0, 5_000.0],
                radius_m=800.0,
                type="territory",
            )
        ],
        victory_conditions=[
            VictoryConditionConfig(
                type="time_expired",
                side="draw",
                params={"max_duration_s": 21_600.0},
            )
        ],
        calibration_overrides=CalibrationSchema(
            enable_unconventional_warfare=enable_unconventional_warfare,
            enable_fog_of_war=enable_fow,
            defensive_sides=["red"],
            destruction_threshold=0.98,
            disable_threshold=0.95,
            hit_probability_modifier=3.0,
            morale_degrade_rate_modifier=morale_degrade_rate_modifier,
            enable_event_feedback=True,
        ),
    )


def _build_session(
    config: CampaignScenarioConfig,
    *,
    seed: int = 42,
    max_ticks: int = 120,
    enable_strategic_movement: bool = False,
) -> RuntimeSession:
    factory = SimulationRuntimeFactory()
    prepared: PreparedScenario = factory.prepare_config(
        config,
        DATA_DIR,
        variants=(AnalysisVariant(variant_id=VARIANT_ID),),
    )
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=max_ticks,
        record_events=True,
        campaign_config=CampaignConfig(
            enable_strategic_movement=enable_strategic_movement,
            enable_maintenance=False,
        ),
        strict_mode=True,
    )
    assert session.recorder is not None
    session.recorder.start()
    return session


def _guerrilla_unit(session: RuntimeSession) -> Any:
    for unit in session.context.units_by_side["red"]:
        if "insurgent" in unit.unit_type.lower():
            return unit
    raise AssertionError("No insurgent unit found on red side")


def _advance_until_concealed(session: RuntimeSession, max_ticks: int = 40) -> int:
    guerrilla = _guerrilla_unit(session)
    uw = session.context.unconventional_engine
    assert uw is not None
    for tick in range(1, max_ticks + 1):
        session.step()
        if uw.is_unit_concealed(guerrilla.entity_id):
            return tick
    pytest.fail(
        f"Guerrilla {guerrilla.entity_id} did not enter CONCEALED within {max_ticks} ticks "
        f"(status={guerrilla.status}, state={uw.unit_concealment_state(guerrilla.entity_id)})",
    )


# ---------------------------------------------------------------------------
# 1. ScenarioLoader Preflight & Production Population Boundary
# ---------------------------------------------------------------------------


class TestScenarioLoaderPopulationPreflight:
    def test_enabled_concealment_without_population_fails_closed(self) -> None:
        with pytest.raises(ValueError, match="requires an explicit scenario 'population'"):
            _make_coin_config(concealment_enabled=True, with_population=False)

    def test_enabled_concealment_without_unconventional_flag_fails_closed(self) -> None:
        with pytest.raises(ValueError, match="enable_unconventional_warfare"):
            _make_coin_config(
                concealment_enabled=True,
                with_population=True,
                enable_unconventional_warfare=False,
            )

    def test_out_of_bounds_population_zone_and_unknown_sympathetic_side_rejected(self) -> None:
        with pytest.raises(ValueError, match="outside terrain bounds"):
            CampaignScenarioConfig.model_validate(
                {
                    **_make_coin_config(concealment_enabled=False, with_population=False).model_dump(mode="python"),
                    "population": {
                        "zones": [
                            {
                                "zone_id": "oob_town",
                                "center": [99_000.0, 5_000.0],
                                "radius_m": 500.0,
                                "density_per_km2": 1000.0,
                            }
                        ]
                    },
                }
            )
        with pytest.raises(ValueError, match="unknown scenario side"):
            _make_coin_config(
                concealment_enabled=True,
                with_population=True,
                sympathetic_side="nonexistent_faction",
            )

    def test_misplaced_concealment_and_population_keys_rejected(self) -> None:
        base = _make_coin_config(concealment_enabled=False, with_population=False).model_dump(mode="python")
        with pytest.raises(ValueError, match="population"):
            CampaignScenarioConfig.model_validate({**base, "population_config": {}})
        with pytest.raises(ValueError, match="unconventional.concealment"):
            CampaignScenarioConfig.model_validate({**base, "guerrilla_concealment": {"enabled": True}})

    def test_production_loader_wires_exact_population_manager_or_none(self) -> None:
        session = _build_session(_make_coin_config(concealment_enabled=True))
        ctx = session.context
        assert isinstance(ctx.population_manager, PopulationManager)
        assert ctx.population_manager.density_at(_guerrilla_unit(session).position) == pytest.approx(2_000.0)
        assert ctx.unconventional_engine is not None
        assert ctx.unconventional_engine.concealment_enabled is True

        # Disabled without population wires population_manager = None (never CivilianManager!)
        session_no_pop = _build_session(_make_coin_config(concealment_enabled=False, with_population=False))
        assert session_no_pop.context.population_manager is None


# ---------------------------------------------------------------------------
# 2. Enabled vs Disabled & Populated vs Unpopulated Controls
# ---------------------------------------------------------------------------


class TestConcealmentControls:
    def test_enabled_vs_disabled_control_and_non_morale_integrity(self) -> None:
        enabled_sess = _build_session(_make_coin_config(concealment_enabled=True))
        disabled_sess = _build_session(_make_coin_config(concealment_enabled=False))

        g_en = _guerrilla_unit(enabled_sess)
        g_dis = _guerrilla_unit(disabled_sess)

        blend_tick = _advance_until_concealed(enabled_sess)
        for _ in range(blend_tick + 5):
            disabled_sess.step()

        # Enabled path: CONCEALED without touching MoraleRuntime or UnitStatus.ROUTING
        uw_en = enabled_sess.context.unconventional_engine
        assert uw_en.is_unit_concealed(g_en.entity_id) is True
        assert g_en.status is UnitStatus.ACTIVE
        assert enabled_sess.context.morale_states[g_en.entity_id] is MoraleState.STEADY
        assert not [
            e for e in enabled_sess.recorder.events if e.event_type == "MoraleStateChangeEvent"
        ]
        concealed_evts = [
            e for e in enabled_sess.recorder.events if e.event_type == "GuerrillaConcealedEvent"
        ]
        assert len(concealed_evts) == 1
        assert concealed_evts[0].data["unit_id"] == g_en.entity_id
        assert concealed_evts[0].data["population_density_per_km2"] == pytest.approx(2_000.0)
        assert concealed_evts[0].data["region_id"] == "urban_core"

        # Disabled path: NEVER conceals, zero concealment events
        uw_dis = disabled_sess.context.unconventional_engine
        assert uw_dis is None or uw_dis.concealment_enabled is False
        assert uw_dis is None or uw_dis.unit_concealment_state(g_dis.entity_id) is ConcealmentState.ACTIVE
        assert not [
            e for e in disabled_sess.recorder.events if e.event_type == "GuerrillaConcealedEvent"
        ]

    def test_unpopulated_area_blend_fails_and_retreats(self) -> None:
        # Place both sides well outside the (5000, 5000) r=1200 urban zone -> density = 0.0
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(11_000.0, 11_000.0),
                blue_pos=(11_000.0, 10_900.0),
            )
        )
        guerrilla = _guerrilla_unit(sess)
        uw = sess.context.unconventional_engine
        assert sess.context.population_manager.density_at(guerrilla.position) == 0.0

        start_northing = guerrilla.position.northing
        for _ in range(25):
            sess.step()
            if any(e.event_type == "GuerrillaBlendFailedEvent" for e in sess.recorder.events):
                break

        fail_evts = [
            e for e in sess.recorder.events if e.event_type == "GuerrillaBlendFailedEvent"
        ]
        assert fail_evts, "Expected GuerrillaBlendFailedEvent in unpopulated terrain"
        assert fail_evts[0].data["reason"] == "below_density_threshold"
        assert fail_evts[0].data["population_density_per_km2"] == 0.0
        assert not uw.is_unit_concealed(guerrilla.entity_id)
        # Physical retreat moved the guerrilla away from blue (northward)
        assert guerrilla.position.northing > start_northing


# ---------------------------------------------------------------------------
# 3. FOW Severance, Targeting Exclusion, Movement, Objective & Victory Accounting
# ---------------------------------------------------------------------------


class TestConcealmentBattleFowAndVictory:
    def test_concealment_severs_fow_retargets_overt_enemy_and_preserves_victory_accounting(self) -> None:
        # Place a secondary overt red unit nearby so the tactical battle stays active after the guerrilla blends
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),
                extra_red_overt_pos=(5_020.0, 5_010.0),
                min_concealment_duration_s=120.0,
                max_concealment_duration_s=120.0,
                enable_fow=True,
            ),
            enable_strategic_movement=True,
        )
        guerrilla = _guerrilla_unit(sess)
        _advance_until_concealed(sess)
        concealed_pos = (guerrilla.position.easting, guerrilla.position.northing)

        # Advance two more ticks while concealed -> FOW must purge contact & guerrilla must not move
        sess.step()
        sess.step()
        ctx = sess.context
        assert ctx.unconventional_engine.is_unit_concealed(guerrilla.entity_id)
        assert (guerrilla.position.easting, guerrilla.position.northing) == concealed_pos
        assert guerrilla.speed == 0.0

        # Blue FOW world view must NOT hold any contact for the concealed guerrilla
        blue_wv = ctx.fog_of_war.peek_world_view("blue")
        assert blue_wv is None or guerrilla.entity_id not in blue_wv.contacts

        # Tactical targeting must NOT target the concealed guerrilla
        for picture in ctx.tactical_targeting.latest_pictures():
            for decision in picture.decisions:
                assert decision.target_id != guerrilla.entity_id

        # Explicit roster accounting: concealed is NOT destroyed and NOT routed
        summaries = VictoryEvaluator.summarize_forces(
            ctx.units_by_side,
            concealment_owner=ctx.unconventional_engine,
        )
        assert summaries["red"].concealed == 1
        assert summaries["red"].dispersed == 0
        assert summaries["red"].destroyed == 0
        assert summaries["red"].routing == 0

    def test_sole_guerrilla_blend_terminates_battle_purges_fow_cedes_objective_and_re_emerges(self) -> None:
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),
                blue_squad_count=1,
                min_concealment_duration_s=20.0,
                max_concealment_duration_s=20.0,
                re_emergence_safe_enemy_distance_m=10_000.0,
                dispersal_casualty_threshold=0.90,
                enable_fow=True,
                tick_s=5.0,
                operational_s=5.0,
                strategic_s=5.0,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        ctx = sess.context
        uw = ctx.unconventional_engine

        _advance_until_concealed(sess)
        # Battle terminated because sole red unit concealed (not destroyed!)
        assert not sess.engine._battle.active_battles

        # Step 1 tick into non-battle state -> FOW purged and objective ceded to blue
        sess.step()
        assert uw.is_unit_concealed(guerrilla.entity_id)
        blue_wv = ctx.fog_of_war.peek_world_view("blue")
        assert blue_wv is None or guerrilla.entity_id not in blue_wv.contacts

        # Check force_destroyed victory evaluator: concealed red unit is NOT destroyed!
        ve = VictoryEvaluator(
            objectives=[],
            conditions=[
                VictoryConditionConfig(
                    type="force_destroyed",
                    side="blue",
                    params={"target_side": "red"},
                )
            ],
            event_bus=ctx.event_bus,
            max_duration_s=3600.0,
        )
        vres = ve.evaluate(
            ctx.clock,
            ctx.units_by_side,
            ctx.morale_states,
            {},
            concealment_owner=uw,
        )
        assert vres.game_over is False

        # Objective control ceded to blue while red guerrilla is concealed
        urban_obj = ObjectiveState(
            objective_id="urban_obj",
            position=Position(5_000.0, 5_000.0, 0.0),
            radius_m=800.0,
        )
        ve_obj = VictoryEvaluator(
            objectives=[urban_obj],
            conditions=[],
            event_bus=ctx.event_bus,
            max_duration_s=3600.0,
        )
        ve_obj.update_objective_control(
            ctx.units_by_side,
            concealment_owner=uw,
        )
        assert urban_obj.controlling_side == "blue"

        # Advance past max_concealment_duration_s (20s = 4 ticks) -> RE_EMERGED
        for _ in range(10):
            sess.step()
            if uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.RE_EMERGED:
                break
        assert uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.RE_EMERGED
        re_evts = [
            e for e in sess.recorder.events if e.event_type == "GuerrillaReEmergedEvent"
        ]
        assert len(re_evts) == 1
        assert re_evts[0].data["unit_id"] == guerrilla.entity_id


# ---------------------------------------------------------------------------
# 4. COIN Population Screening Discovery & Catastrophic Dispersal
# ---------------------------------------------------------------------------


class TestCoinDiscoveryAndDispersal:
    def test_coin_population_screening_discovers_concealed_guerrilla(self) -> None:
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),  # 100m <= 500m screening radius
                min_concealment_duration_s=3600.0,
                max_concealment_duration_s=3600.0,
                screening_radius_m=500.0,
                screening_base_hazard_per_hour=2000.0,
                discovery_exposure_duration_s=120.0,
                city_disposition="FRIENDLY",
                enable_fow=True,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        uw = sess.context.unconventional_engine

        _advance_until_concealed(sess)
        for _ in range(15):
            sess.step()
            if uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.DISCOVERED:
                break

        assert uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.DISCOVERED
        disc_evts = [
            e for e in sess.recorder.events if e.event_type == "GuerrillaDiscoveredEvent"
        ]
        assert len(disc_evts) == 1
        assert disc_evts[0].data["unit_id"] == guerrilla.entity_id
        assert disc_evts[0].data["discovering_side"] == "blue"
        assert disc_evts[0].data["screening_force_count"] > 0
        assert disc_evts[0].data["screening_hazard_rate_per_hour"] > 0.0
        assert uw.is_unit_post_discovery_exposed(
            guerrilla.entity_id,
            sess.context.clock.elapsed.total_seconds(),
        )

    def test_catastrophic_casualties_transition_to_terminal_dispersed_and_count_as_neutralized(self) -> None:
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),
                blue_squad_count=4,
                disengage_threshold=0.05,
                dispersal_casualty_threshold=0.50,
                min_concealment_duration_s=10.0,
                max_concealment_duration_s=10.0,
                enable_fow=True,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        ctx = sess.context
        uw = ctx.unconventional_engine

        _advance_until_concealed(sess)
        for _ in range(10):
            sess.step()
            if uw.is_unit_dispersed(guerrilla.entity_id):
                break

        assert uw.is_unit_dispersed(guerrilla.entity_id) is True
        assert guerrilla.status is UnitStatus.ACTIVE
        assert ctx.morale_states[guerrilla.entity_id] is MoraleState.STEADY
        disp_evts = [
            e for e in sess.recorder.events if e.event_type == "GuerrillaDispersedEvent"
        ]
        assert len(disp_evts) == 1
        assert disp_evts[0].data["reason"] == "catastrophic_dispersal"

        # Victory accounting: DISPERSED sole unit counts as neutralized for force_destroyed!
        summaries = VictoryEvaluator.summarize_forces(ctx.units_by_side, concealment_owner=uw)
        assert summaries["red"].dispersed == 1
        assert summaries["red"].overt_active == 0
        assert summaries["red"].concealed == 0
        ve = VictoryEvaluator(
            objectives=[],
            conditions=[
                VictoryConditionConfig(
                    type="force_destroyed",
                    side="blue",
                    params={"target_side": "red"},
                )
            ],
            event_bus=ctx.event_bus,
            max_duration_s=3600.0,
        )
        vres = ve.evaluate(
            ctx.clock,
            ctx.units_by_side,
            ctx.morale_states,
            {},
            concealment_owner=uw,
        )
        assert vres.game_over is True
        assert vres.winning_side == "blue"

    def test_discovered_guerrilla_stays_pinned_and_targetable_during_exposure_window(self) -> None:
        """Regression proof for #112 defect 3: DISCOVERED guerrilla must not teleport out of cordon."""
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),
                blue_squad_count=1,
                min_concealment_duration_s=3600.0,
                max_concealment_duration_s=3600.0,
                screening_radius_m=500.0,
                screening_base_hazard_per_hour=2000.0,
                discovery_exposure_duration_s=120.0,
                dispersal_casualty_threshold=0.90,
                city_disposition="FRIENDLY",
                enable_fow=True,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        uw = sess.context.unconventional_engine

        _advance_until_concealed(sess)
        for _ in range(15):
            sess.step()
            if uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.DISCOVERED:
                break
        assert uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.DISCOVERED
        disc_pos = (guerrilla.position.easting, guerrilla.position.northing)

        # Step 6 combat ticks inside the 120s exposure window: must NOT teleport +2,000 m/tick
        re_detected = False
        for _ in range(6):
            sess.step()
            assert uw.is_unit_post_discovery_exposed(
                guerrilla.entity_id,
                sess.context.clock.elapsed.total_seconds(),
            )
            dx = guerrilla.position.easting - disc_pos[0]
            dy = guerrilla.position.northing - disc_pos[1]
            assert (dx * dx + dy * dy) ** 0.5 < 500.0, (
                f"DISCOVERED guerrilla teleported during exposure window: {guerrilla.position}"
            )
            wv = sess.context.fog_of_war.peek_world_view("blue")
            if wv is not None and guerrilla.entity_id in wv.contacts:
                re_detected = True
        assert re_detected, "Expected Blue to re-detect pinned DISCOVERED guerrilla"

    def test_re_emerged_guerrilla_re_engages_without_cooldown_teleport(self) -> None:
        """Regression proof for #112 defect 3: RE_EMERGED unit on cooldown must not teleport."""
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(5_000.0, 5_000.0),
                blue_pos=(5_000.0, 4_900.0),
                blue_squad_count=1,
                min_concealment_duration_s=15.0,
                max_concealment_duration_s=15.0,
                re_emergence_safe_enemy_distance_m=10_000.0,
                dispersal_casualty_threshold=0.90,
                enable_fow=True,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        uw = sess.context.unconventional_engine

        _advance_until_concealed(sess)
        for _ in range(10):
            sess.step()
            if uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.RE_EMERGED:
                break
        assert uw.unit_concealment_state(guerrilla.entity_id) is ConcealmentState.RE_EMERGED
        re_pos = (guerrilla.position.easting, guerrilla.position.northing)

        # Step 6 ticks during re_emergence_blend_cooldown_s (300s): must NOT repeat-teleport
        for _ in range(6):
            sess.step()
            dx = guerrilla.position.easting - re_pos[0]
            dy = guerrilla.position.northing - re_pos[1]
            assert (dx * dx + dy * dy) ** 0.5 < 500.0, (
                f"RE_EMERGED guerrilla teleported during cooldown: {guerrilla.position}"
            )

    def test_unpopulated_near_edge_retreat_clamped_within_terrain_and_respects_cooldown(self) -> None:
        """Regression proof for #112 defect 3: near-edge fallback retreat stays in-bounds & bounded."""
        sess = _build_session(
            _make_coin_config(
                concealment_enabled=True,
                guerrilla_pos=(14_000.0, 14_000.0),
                blue_pos=(14_000.0, 13_900.0),
                blue_squad_count=1,
                enable_fow=True,
            )
        )
        guerrilla = _guerrilla_unit(sess)
        pop = sess.context.population_manager
        assert pop is not None
        assert pop.density_at(guerrilla.position) == 0.0

        fail_tick: int | None = None
        pos_after_fail: tuple[float, float] | None = None
        for step_idx in range(1, 20):
            sess.step()
            assert 0.0 <= guerrilla.position.easting <= 15_000.0
            assert 0.0 <= guerrilla.position.northing <= 15_000.0
            assert pop.contains(guerrilla.position)
            if fail_tick is None and any(
                e.event_type == "GuerrillaBlendFailedEvent" for e in sess.recorder.events
            ):
                fail_tick = step_idx
                pos_after_fail = (guerrilla.position.easting, guerrilla.position.northing)
            elif fail_tick is not None and step_idx <= fail_tick + 6:
                assert pos_after_fail is not None
                # Must not repeat-teleport during blend_retry_cooldown_s (60s = 12 ticks)
                dx = guerrilla.position.easting - pos_after_fail[0]
                dy = guerrilla.position.northing - pos_after_fail[1]
                assert (dx * dx + dy * dy) ** 0.5 < 500.0

        assert fail_tick is not None
        assert pos_after_fail is not None
        # Single clamped retreat reached northern map edge (15_000.0), never off-map
        assert pos_after_fail[1] == pytest.approx(15_000.0)
