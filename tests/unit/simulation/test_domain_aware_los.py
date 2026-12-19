"""Behavioral proofs for domain-aware LOS heights and Phase 129 naval/Falklands directors."""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.detection.cadence import TacticalAttachmentIdentity
from stochastic_warfare.detection.estimation import Track, TrackState, TrackStatus
from stochastic_warfare.detection.fog_of_war import (
    ContactInfo,
    ContactRecord,
    ObserverDetectionWitness,
    SideWorldView,
)
from stochastic_warfare.detection.identification import ContactLevel
from stochastic_warfare.detection.observer_support import (
    ObserverTrackSupportIdentity,
    ObserverTrackSupportState,
)
from stochastic_warfare.detection.sensors import SensorType
from stochastic_warfare.entities.base import Unit
from stochastic_warfare.entities.unit_classes.aerial import AerialUnit, AerialUnitType
from stochastic_warfare.entities.unit_classes.ground import GroundUnit
from stochastic_warfare.entities.unit_classes.naval import NavalUnit, NavalUnitType
from stochastic_warfare.simulation.battle import (
    BattleManager,
    _TargetingIntervalEvidenceCache,
    _TargetingObservationSnapshot,
    _resolve_unit_los_height_m,
)
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.loadouts import (
    SensorTargetingClass,
    sensor_targeting_class,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig
from stochastic_warfare.terrain.heightmap import Heightmap, HeightmapConfig
from stochastic_warfare.terrain.los import LOSEngine


DATA_DIR = Path(__file__).resolve().parents[3] / "data"


# ---------------------------------------------------------------------------
# 1. Domain-aware LOS height helper contracts
# ---------------------------------------------------------------------------


def test_resolve_unit_los_height_preserves_exact_ground_and_submarine_defaults() -> None:
    ground = GroundUnit(
        entity_id="g1",
        position=Position(1000.0, 1000.0, 500.0),
    )
    sub = NavalUnit(
        entity_id="s1",
        position=Position(1000.0, 1000.0, 0.0),
        naval_type=NavalUnitType.SSN,
    )

    assert ground.domain is Domain.GROUND
    assert _resolve_unit_los_height_m(ground, is_observer=True) == 1.8
    assert _resolve_unit_los_height_m(ground, is_observer=False) == 0.0

    assert sub.domain is Domain.SUBMARINE
    assert _resolve_unit_los_height_m(sub, is_observer=True) == 1.8
    assert _resolve_unit_los_height_m(sub, is_observer=False) == 0.0


def test_resolve_unit_los_height_naval_combatants_small_craft_and_explicit_alt() -> None:
    destroyer = NavalUnit(
        entity_id="ddg",
        position=Position(0.0, 0.0, 0.0),
        naval_type=NavalUnitType.DESTROYER,
    )
    lhd = NavalUnit(
        entity_id="lhd",
        position=Position(0.0, 0.0, 0.0),
        naval_type=NavalUnitType.LHD,
    )
    patrol = NavalUnit(
        entity_id="pt",
        position=Position(0.0, 0.0, 0.0),
        naval_type=NavalUnitType.PATROL,
    )
    lst = NavalUnit(
        entity_id="lst",
        position=Position(0.0, 0.0, 0.0),
        naval_type=NavalUnitType.LST,
    )
    elevated_ship = NavalUnit(
        entity_id="high_mast",
        position=Position(0.0, 0.0, 38.0),
        naval_type=NavalUnitType.CARRIER,
    )
    non_naval_amphib = Unit(
        entity_id="amphib_ground",
        position=Position(0.0, 0.0, 0.0),
        domain=Domain.AMPHIBIOUS,
    )

    assert _resolve_unit_los_height_m(destroyer, is_observer=True) == 25.0
    assert _resolve_unit_los_height_m(destroyer, is_observer=False) == 15.0

    assert lhd.domain is Domain.AMPHIBIOUS
    assert _resolve_unit_los_height_m(lhd, is_observer=True) == 25.0
    assert _resolve_unit_los_height_m(lhd, is_observer=False) == 15.0

    assert _resolve_unit_los_height_m(patrol, is_observer=True) == 10.0
    assert _resolve_unit_los_height_m(patrol, is_observer=False) == 5.0
    assert _resolve_unit_los_height_m(lst, is_observer=True) == 10.0
    assert _resolve_unit_los_height_m(lst, is_observer=False) == 5.0

    assert _resolve_unit_los_height_m(elevated_ship, is_observer=True) == 38.0
    assert _resolve_unit_los_height_m(elevated_ship, is_observer=False) == 38.0

    assert _resolve_unit_los_height_m(non_naval_amphib, is_observer=True) == 1.8
    assert _resolve_unit_los_height_m(non_naval_amphib, is_observer=False) == 0.0


def test_resolve_unit_los_height_aerial_explicit_altitude_and_tactical_floors() -> None:
    high_fighter = AerialUnit(
        entity_id="f16_high",
        position=Position(0.0, 0.0, 6000.0),
        aerial_type=AerialUnitType.FIGHTER,
    )
    attr_alt_fighter = AerialUnit(
        entity_id="f16_attr",
        position=Position(0.0, 0.0, 0.0),
        aerial_type=AerialUnitType.FIGHTER,
        altitude=3200.0,
    )
    zero_alt_strike = AerialUnit(
        entity_id="etendard",
        position=Position(0.0, 0.0, 0.0),
        aerial_type=AerialUnitType.ATTACK,
    )
    zero_alt_helo = AerialUnit(
        entity_id="apache",
        position=Position(0.0, 0.0, 0.0),
        aerial_type=AerialUnitType.ATTACK_HELO,
    )
    low_ceiling_uav = AerialUnit(
        entity_id="micro_uav",
        position=Position(0.0, 0.0, 0.0),
        aerial_type=AerialUnitType.UAV_RECON,
        service_ceiling=80.0,
    )
    nan_alt_fighter = AerialUnit(
        entity_id="nan_jet",
        position=Position(0.0, 0.0, float("nan")),
        aerial_type=AerialUnitType.FIGHTER,
        altitude=-10.0,
    )

    assert _resolve_unit_los_height_m(high_fighter, is_observer=True) == 6000.0
    assert _resolve_unit_los_height_m(high_fighter, is_observer=False) == 6000.0
    assert _resolve_unit_los_height_m(attr_alt_fighter, is_observer=True) == 3200.0
    assert _resolve_unit_los_height_m(zero_alt_strike, is_observer=True) == 150.0
    assert _resolve_unit_los_height_m(zero_alt_strike, is_observer=False) == 150.0
    assert _resolve_unit_los_height_m(zero_alt_helo, is_observer=True) == 50.0
    assert _resolve_unit_los_height_m(zero_alt_helo, is_observer=False) == 50.0
    assert _resolve_unit_los_height_m(low_ceiling_uav, is_observer=True) == 80.0
    assert _resolve_unit_los_height_m(nan_alt_fighter, is_observer=True) == 150.0


# ---------------------------------------------------------------------------
# 2. Radar/optical horizon physics, ridge masking, and LOS cache-key isolation
# ---------------------------------------------------------------------------


def _flat_ocean_los(size_km: int = 100, cell_m: float = 1000.0) -> LOSEngine:
    grid = np.zeros((size_km, size_km), dtype=np.float32)
    return LOSEngine(Heightmap(grid, HeightmapConfig(cell_size=cell_m)))


def test_targeting_los_visible_horizon_physics_and_cache_key_isolation() -> None:
    """Same grid cells with ground vs naval/aerial units must use distinct height cache keys."""
    los = _flat_ocean_los(size_km=100, cell_m=1000.0)
    ctx = SimpleNamespace(los_engine=los)
    cache = _TargetingIntervalEvidenceCache()

    # Place ground and naval/aerial pairs at identical ENU cells 25 km apart.
    p_obs = Position(10_000.0, 50_000.0, 0.0)
    p_tgt_25k = Position(35_000.0, 50_000.0, 0.0)
    p_tgt_45k = Position(55_000.0, 50_000.0, 0.0)
    p_tgt_80k = Position(90_000.0, 50_000.0, 0.0)

    g_obs = GroundUnit(entity_id="g_obs", position=p_obs)
    g_tgt = GroundUnit(entity_id="g_tgt", position=p_tgt_25k)
    ship_obs = NavalUnit(entity_id="ship_obs", position=p_obs, naval_type=NavalUnitType.DESTROYER)
    ship_tgt_25k = NavalUnit(entity_id="ship_tgt_25k", position=p_tgt_25k, naval_type=NavalUnitType.FRIGATE)
    ship_tgt_45k = NavalUnit(entity_id="ship_tgt_45k", position=p_tgt_45k, naval_type=NavalUnitType.FRIGATE)
    jet_low_45k = AerialUnit(entity_id="jet_low", position=p_tgt_45k, aerial_type=AerialUnitType.ATTACK)
    jet_high_80k = AerialUnit(
        entity_id="jet_high",
        position=Position(90_000.0, 50_000.0, 6000.0),
        aerial_type=AerialUnitType.FIGHTER,
    )
    jet_low_80k = AerialUnit(entity_id="jet_low_80k", position=p_tgt_80k, aerial_type=AerialUnitType.ATTACK)

    # 1. Ground-to-ground at 25 km is blocked by Earth curvature (~5.5 km horizon).
    assert BattleManager._targeting_los_visible(ctx, g_obs, g_tgt, required=True, evidence_cache=cache) is False
    # 2. Ship-to-ship at the EXACT same grid cells (25 km) MUST NOT collide with ground cache entry!
    #    Horizon = 4.122 * (sqrt(25) + sqrt(15)) ~ 36.6 km -> visible at 25 km, blocked at 45 km.
    assert BattleManager._targeting_los_visible(ctx, ship_obs, ship_tgt_25k, required=True, evidence_cache=cache) is True
    assert BattleManager._targeting_los_visible(ctx, ship_obs, ship_tgt_45k, required=True, evidence_cache=cache) is False
    # 3. Ship-to-low-level aircraft (25 m -> 150 m floor): horizon ~ 71.1 km -> visible at 45 km, blocked at 80 km.
    assert BattleManager._targeting_los_visible(ctx, ship_obs, jet_low_45k, required=True, evidence_cache=cache) is True
    assert BattleManager._targeting_los_visible(ctx, ship_obs, jet_low_80k, required=True, evidence_cache=cache) is False
    # 4. Ship-to-high-altitude aircraft (25 m -> 6000 m): horizon ~ 340 km -> visible at 80 km.
    assert BattleManager._targeting_los_visible(ctx, ship_obs, jet_high_80k, required=True, evidence_cache=cache) is True


def test_aerial_floor_preserves_ridge_terrain_masking() -> None:
    """Low-level 150 m aerial floor must still be masked behind a 400 m mountain ridge."""
    grid = np.zeros((40, 40), dtype=np.float32)
    grid[:, 20] = 400.0  # 400 m north-south mountain ridge at easting 20 km
    los = LOSEngine(Heightmap(grid, HeightmapConfig(cell_size=1000.0)))
    ctx = SimpleNamespace(los_engine=los)

    low_jet = AerialUnit(
        entity_id="low_jet",
        position=Position(10_000.0, 20_000.0, 0.0),
        aerial_type=AerialUnitType.ATTACK,
    )
    high_jet = AerialUnit(
        entity_id="high_jet",
        position=Position(10_000.0, 20_000.0, 2000.0),
        aerial_type=AerialUnitType.FIGHTER,
    )
    ground_tgt = GroundUnit(
        entity_id="ground_tgt",
        position=Position(30_000.0, 20_000.0, 0.0),
    )

    assert BattleManager._targeting_los_visible(ctx, low_jet, ground_tgt, required=True) is False
    assert BattleManager._targeting_los_visible(ctx, high_jet, ground_tgt, required=True) is True


# ---------------------------------------------------------------------------
# 3. Production FOW + Targeting + Phase 129 Director Proofs
# ---------------------------------------------------------------------------


def test_production_fow_detects_naval_air_at_20km_while_ground_stays_horizon_masked() -> None:
    """Production FOW consumes domain-aware heights for naval/air while preserving ground horizon."""

    def _run_fow_pair(blue_type: str, red_type: str, *, distance_m: float = 20_000.0) -> list[str]:
        cfg = CampaignScenarioConfig.model_validate(
            {
                "name": f"Domain LOS FOW {blue_type} vs {red_type}",
                "date": "1982-05-04T14:00:00Z",
                "duration_hours": 0.5,
                "era": "modern",
                "tick_resolution": {"strategic_s": 3600.0, "operational_s": 300.0, "tactical_s": 5.0},
                "weather_conditions": {"visibility_m": 30_000.0, "precipitation": "none", "sea_state": 2},
                "terrain": {
                    "width_m": 60_000.0,
                    "height_m": 40_000.0,
                    "cell_size_m": 1000.0,
                    "terrain_type": "open_ocean" if blue_type == "type42_destroyer" else "flat_desert",
                },
                "deployment": {"mode": "manual"},
                "sides": [
                    {
                        "side": "blue",
                        "units": [{"unit_type": blue_type, "count": 1, "position": [10_000.0, 20_000.0, 0.0]}],
                    },
                    {
                        "side": "red",
                        "units": [
                            {
                                "unit_type": red_type,
                                "count": 1,
                                "position": [10_000.0 + distance_m, 20_000.0, 0.0],
                            }
                        ],
                    },
                ],
                "objectives": [
                    {"objective_id": "mid", "position": [20_000.0, 20_000.0], "radius_m": 500.0, "type": "territory"}
                ],
                "victory_conditions": [{"type": "time_expired"}],
                "calibration_overrides": {
                    "enable_fog_of_war": True,
                    "defensive_sides": ["blue", "red"],
                },
            }
        )
        prep = SimulationRuntimeFactory().prepare_config(
            cfg,
            DATA_DIR,
            (AnalysisVariant(variant_id="fow"),),
            source_label="waveb2-fow-los",
        )
        sess = prep.build(
            "fow",
            seed=42,
            max_ticks=5,
            strict_mode=True,
            campaign_config=CampaignConfig(
                enable_strategic_movement=False,
                engagement_detection_range_m=30_000.0,
            ),
        )
        for _ in range(3):
            sess.engine.step()
        return sorted(sess.context.fog_of_war.get_world_view("blue").contacts.keys())

    # Type 42 Destroyer (25 m masthead, Type 965/909 radar) detects Super Etendard (150 m floor) at 20 km.
    naval_air_contacts = _run_fow_pair("type42_destroyer", "super_etendard", distance_m=20_000.0)
    assert len(naval_air_contacts) == 1

    # Ground radar/armor at (1.8 m, 0.0 m) cannot see ground target across 20 km flat Earth curvature.
    ground_contacts = _run_fow_pair("m1a1", "t72m", distance_m=20_000.0)
    assert ground_contacts == []


def test_falklands_naval_and_san_carlos_engage_in_production() -> None:
    """Domain-aware LOS + Phase 129 directors unblock engagements on both Falklands scenarios."""
    factory = SimulationRuntimeFactory()

    for scenario_name, expected_weapon in (
        ("falklands_naval", "am39_exocet"),
        ("falklands_san_carlos", "am39_exocet"),
    ):
        prep = factory.prepare(
            DATA_DIR / "scenarios" / scenario_name / "scenario.yaml",
            DATA_DIR,
            (AnalysisVariant(variant_id="prod"),),
        )
        sess = prep.build("prod", seed=42, max_ticks=500, strict_mode=True, record_events=True)
        res = sess.run_to_completion()
        weapons_fired = Counter(
            ev.data.get("weapon_id")
            for ev in sess.recorder.events
            if ev.event_type == "EngagementEvent"
        )
        assert res.ticks_executed < 500
        assert weapons_fired[expected_weapon] >= 2, (scenario_name, dict(weapons_fired))


def test_falklands_blue_directors_fire_sea_dart_and_sidewinder_when_oriented_toward_threat() -> None:
    """When facing East toward incoming Red aircraft, Type 42 Type 909 and Sea Harrier Blue Fox engage."""
    prep = SimulationRuntimeFactory().prepare(
        DATA_DIR / "scenarios" / "falklands_naval" / "scenario.yaml",
        DATA_DIR,
        (AnalysisVariant(variant_id="east"),),
    )
    sess = prep.build("east", seed=42, max_ticks=150, strict_mode=True, record_events=True)
    for unit in sess.context.units_by_side["blue"]:
        unit.heading = math.pi / 2.0

    sess.run_to_completion()
    weapons_by_type = Counter(
        (ev.data.get("attacker_id", "").rsplit("_", 1)[0], ev.data.get("weapon_id"))
        for ev in sess.recorder.events
        if ev.event_type == "EngagementEvent"
    )
    assert weapons_by_type[("blue_type42_destroyer", "sea_dart")] >= 1
    assert weapons_by_type[("blue_sea_harrier", "aim9l_sidewinder")] >= 1


def test_seven_naval_falklands_platforms_have_isolated_phase129_directors() -> None:
    """All 7 modern naval/Falklands units bind exact authored mounts and directors cleanly."""
    expected_topology = {
        "type42_destroyer": ("type909_fc_radar", ("sam_sea_dart",), {"main_gun_4_5in", "sam_sea_dart"}),
        "type22_frigate": ("type910_fc_radar", ("sam_sea_wolf",), {"sam_sea_wolf", "ashm_exocet"}),
        "ddg51": ("spy1d_aegis_radar", ("main_gun_5in", "vls_mk41"), {"main_gun_5in", "vls_mk41"}),
        "idf_saar5": (
            "elm2221_stgr_radar",
            ("sam_barak1_vls",),
            {"sam_barak1_vls", "ashm_harpoon_quad", "main_gun_76mm", "ciws_phalanx"},
        ),
        "sovremenny": ("mr184m_lev_radar", ("main_gun_ak130",), {"main_gun_ak130", "ashm_moskit"}),
        "sea_harrier": ("blue_fox_radar", ("aam_aim9l", "gun_aden_30mm"), {"aam_aim9l", "gun_aden_30mm"}),
        "super_etendard": (
            "agave_radar",
            ("ashm_am39_exocet", "gun_defa553_30mm"),
            {"ashm_am39_exocet", "gun_defa553_30mm"},
        ),
    }

    cfg = CampaignScenarioConfig.model_validate(
        {
            "name": "Phase 129 Naval/Falklands Director Audit",
            "date": "2006-07-14T18:00:00Z",
            "duration_hours": 0.5,
            "era": "modern",
            "tick_resolution": {"strategic_s": 3600.0, "operational_s": 300.0, "tactical_s": 5.0},
            "weather_conditions": {"visibility_m": 25_000.0, "precipitation": "none", "sea_state": 2},
            "terrain": {"width_m": 40_000.0, "height_m": 40_000.0, "cell_size_m": 1000.0, "terrain_type": "open_ocean"},
            "deployment": {"mode": "manual"},
            "sides": [
                {
                    "side": "blue",
                    "units": [
                        {"unit_type": ut, "count": 1, "position": [10_000.0, 10_000.0 + i * 500.0, 0.0]}
                        for i, ut in enumerate(expected_topology)
                    ],
                },
                {
                    "side": "red",
                    "units": [{"unit_type": "super_etendard", "count": 1, "position": [25_000.0, 10_000.0, 0.0]}],
                },
            ],
            "objectives": [
                {"objective_id": "sea", "position": [20_000.0, 20_000.0], "radius_m": 500.0, "type": "territory"}
            ],
            "victory_conditions": [{"type": "time_expired"}],
        }
    )
    prep = SimulationRuntimeFactory().prepare_config(
        cfg,
        DATA_DIR,
        (AnalysisVariant(variant_id="audit"),),
        source_label="waveb2-director-audit",
    )
    sess = prep.build("audit", seed=7, max_ticks=2, strict_mode=True)
    ctx = sess.context

    for unit in ctx.units_by_side["blue"]:
        expected_dir, expected_directed, expected_mounts = expected_topology[unit.unit_type]
        weapons = ctx.unit_weapons[unit.entity_id]
        assert {w.mount_id for w in weapons} == expected_mounts

        fc_sensors = [
            s
            for s in ctx.unit_sensor_attachments[unit.entity_id]
            if sensor_targeting_class(s.modeled_role) is SensorTargetingClass.LOCAL_FIRE_CONTROL
        ]
        assert len(fc_sensors) == 1
        director = fc_sensors[0]
        assert director.director_id == expected_dir
        assert director.directed_mount_ids == expected_directed
        for weapon in weapons:
            assert director.directs_weapon(weapon) is (weapon.mount_id in expected_directed)


def test_targeting_observation_snapshot_grouping_and_fail_closed_validation() -> None:
    """Optimized _TargetingObservationSnapshot preserves grouping and fail-closed type checks."""
    active_info = ContactInfo(
        level=ContactLevel.IDENTIFIED,
        domain_estimate="AERIAL",
        type_estimate="ATTACK",
        specific_estimate="super_etendard",
        confidence=0.95,
    )
    stale_info = ContactInfo(
        level=ContactLevel.DETECTED,
        domain_estimate="AERIAL",
        type_estimate=None,
        specific_estimate=None,
        confidence=0.5,
    )
    cov_2d = np.eye(2, dtype=np.float64) * 100.0
    active_contact = ContactRecord(
        contact_id="red_1",
        contact_info=active_info,
        track=Track(
            track_id="trk_1",
            side="blue",
            contact_info=active_info,
            state=TrackState(
                position=np.array([5000.0, 0.0], dtype=np.float64),
                velocity=np.array([0.0, 0.0], dtype=np.float64),
                covariance=cov_2d,
                last_update_time=5.0,
            ),
            status=TrackStatus.CONFIRMED,
        ),
        first_detected_time=5.0,
        last_sensor_contact_time=5.0,
    )
    stale_contact = ContactRecord(
        contact_id="red_stale",
        contact_info=stale_info,
        track=Track(
            track_id="trk_2",
            side="blue",
            contact_info=stale_info,
            state=TrackState(
                position=np.array([6000.0, 0.0], dtype=np.float64),
                velocity=np.array([0.0, 0.0], dtype=np.float64),
                covariance=cov_2d,
                last_update_time=0.0,
            ),
            status=TrackStatus.STALE,
        ),
        first_detected_time=0.0,
        last_sensor_contact_time=0.0,
    )
    wv = SideWorldView(side="blue", contacts={"red_1": active_contact, "red_stale": stale_contact})
    w1 = ObserverDetectionWitness(
        side="blue",
        observer_unit_id="blue_1",
        target_id="red_1",
        source_equipment_index=0,
        sensor_id="radar",
        modeled_role="fire_control_radar",
        logical_time_s=5.0,
        detected=True,
        probability=0.95,
        snr_db=20.0,
        range_m=5000.0,
        sensor_type="RADAR",
        bearing_deg=90.0,
    )
    w2 = ObserverDetectionWitness(
        side="blue",
        observer_unit_id="blue_1",
        target_id="red_stale",
        source_equipment_index=0,
        sensor_id="radar",
        modeled_role="fire_control_radar",
        logical_time_s=5.0,
        detected=True,
        probability=0.6,
        snr_db=12.0,
        range_m=6000.0,
        sensor_type="RADAR",
        bearing_deg=90.0,
    )
    cov_4d = (
        (100.0, 0.0, 0.0, 0.0),
        (0.0, 100.0, 0.0, 0.0),
        (0.0, 0.0, 10.0, 0.0),
        (0.0, 0.0, 0.0, 10.0),
    )
    sup = ObserverTrackSupportState(
        identity=ObserverTrackSupportIdentity(
            attachment_identity=TacticalAttachmentIdentity(
                reporting_side="blue",
                observer_unit_id="blue_1",
                source_equipment_index=0,
                sensor_id="radar",
                modeled_role="fire_control_radar",
            ),
            target_id="red_1",
        ),
        fusion_track_id="trk_1",
        sensor_type=SensorType.RADAR,
        observation_ordinal=1,
        observation_time_s=5.0,
        native_period=1,
        native_phase_residue=0,
        native_due_ordinal=2,
        position_m=(5000.0, 0.0),
        velocity_mps=(0.0, 0.0),
        covariance=cov_4d,
    )

    snap = _TargetingObservationSnapshot(
        fog_of_war_enabled=True,
        concealment_scores={},
        world_views={"blue": wv},
        witnesses={"blue": (w1, w2)},
        observer_track_supports={"blue": (sup,)},
        cadence_ordinal=1,
        support_process_noise_std_mps2=0.5,
        support_max_position_uncertainty_m=250.0,
    )
    assert snap.witnesses_by_pair[("blue", "blue_1", "red_1")] == (w1,)
    assert snap.witnesses_by_pair[("blue", "blue_1", "red_stale")] == (w2,)
    assert snap.observer_track_supports_by_pair[("blue", "blue_1", "red_1")] == (sup,)
    assert snap.candidate_target_ids_by_observer == {("blue", "blue_1"): ("red_1",)}

    with pytest.raises(ValueError, match="immutable typed tuples"):
        _TargetingObservationSnapshot(
            fog_of_war_enabled=True,
            concealment_scores={},
            world_views={"blue": wv},
            witnesses={"blue": ()},
            observer_track_supports={"blue": [sup]},  # type: ignore[dict-item]
            cadence_ordinal=1,
            support_process_noise_std_mps2=0.5,
            support_max_position_uncertainty_m=250.0,
        )
