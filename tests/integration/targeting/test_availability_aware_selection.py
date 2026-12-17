"""Phase 130 (REM-043) production behavioral proofs for availability-aware threat selection."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.combat.events import EngagementEvent
from stochastic_warfare.core.types import Domain
from stochastic_warfare.simulation.battle import BattleConfig
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.movement_diagnostics import MovementReason
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario import CampaignScenarioConfig
from stochastic_warfare.simulation.tactical_targeting import (
    TargetSelectionPolicyMode,
    TargetingAvailabilityTier,
    TargetingDisposition,
    ThreatScoreBasis,
)
from stochastic_warfare.simulation.targeting_exposure import (
    capture_targeting_exposure,
    decode_stored_targeting_exposure,
)

DATA_DIR = Path(__file__).resolve().parents[3] / "data"
MODERN_SOURCE_LABEL = str(
    (DATA_DIR / "scenarios" / "73_easting" / "scenario.yaml").resolve(),
)
WW2_SOURCE_LABEL = str(
    (DATA_DIR / "eras" / "ww2" / "scenarios" / "midway" / "scenario.yaml").resolve(),
)


def _prepare(
    raw_config: dict[str, Any],
    *,
    variant_id: str,
    source_label: str = MODERN_SOURCE_LABEL,
) -> PreparedScenario:
    config = CampaignScenarioConfig.model_validate(raw_config)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=variant_id),),
        source_label=source_label,
    )


def _build(
    prepared: PreparedScenario,
    *,
    variant_id: str,
    seed: int = 130,
    max_ticks: int = 5,
    engagement_range_m: float = 20_000.0,
) -> RuntimeSession:
    return prepared.build(
        variant_id,
        seed=seed,
        max_ticks=max_ticks,
        campaign_config=CampaignConfig(
            engagement_detection_range_m=engagement_range_m,
            enable_strategic_movement=False,
            enable_maintenance=False,
            enable_supply_network=False,
        ),
        battle_config=BattleConfig(engagement_range_m=engagement_range_m),
        strict_mode=True,
    )


def _base_config(
    *,
    name: str,
    blue_units: list[dict[str, Any]],
    red_units: list[dict[str, Any]],
    era: str = "modern",
    date: str = "2025-06-21T12:00:00Z",
    visibility_m: float = 15_000.0,
    fog_of_war: bool = False,
    target_selection_mode: str = "threat_scored",
    hold_blue: bool = True,
    hold_red: bool = True,
    terrain_type: str = "flat_desert",
    terrain_size_m: float = 20_000.0,
) -> dict[str, Any]:
    behavior_rules: dict[str, dict[str, bool]] = {}
    if hold_blue:
        behavior_rules["blue"] = {"hold_position": True}
    if hold_red:
        behavior_rules["red"] = {"hold_position": True}
    return {
        "name": name,
        "date": date,
        "duration_hours": 1.0,
        "era": era,
        "tick_resolution": {
            "strategic_s": 3_600.0,
            "operational_s": 300.0,
            "tactical_s": 5.0,
        },
        "weather_conditions": {
            "visibility_m": visibility_m,
            "precipitation": "none",
        },
        "terrain": {
            "width_m": terrain_size_m,
            "height_m": terrain_size_m,
            "cell_size_m": 100.0,
            "terrain_type": terrain_type,
        },
        "deployment": {"mode": "manual"},
        "sides": [
            {"side": "blue", "units": blue_units},
            {"side": "red", "units": red_units},
        ],
        "objectives": [],
        "victory_conditions": [],
        "behavior_rules": behavior_rules,
        "calibration_overrides": {
            "defensive_sides": [],
            "enable_fog_of_war": fog_of_war,
            "enable_sensing_aware_standoff": True,
            "target_selection_mode": target_selection_mode,
        },
    }


def _disable_all_weapons(session: RuntimeSession, side: str) -> None:
    for unit in session.context.units_by_side[side]:
        for attachment in session.context.unit_weapons.get(unit.entity_id, ()):
            if attachment.weapon.equipment is not None:
                attachment.weapon.equipment.operational = False


def _empty_weapon_ammo(attachment: Any) -> None:
    for ammo_id in list(attachment.weapon.ammo_state.rounds_by_type):
        attachment.weapon.ammo_state.rounds_by_type[ammo_id] = 0


def _latest_decision_and_provenance(session: RuntimeSession, shooter_id: str):
    picture = session.context.tactical_targeting.latest_pictures()[0]
    decision = picture.decision_for(shooter_id)
    provenance = picture.selection_provenance_for(shooter_id)
    assert decision is not None
    assert provenance is not None
    return decision, provenance


def test_cooldown_higher_threat_does_not_starve_serviceable_target() -> None:
    """When TOW-2 enters cooldown, Bradley must engage the serviceable target with M242."""
    variant = "rem043-cooldown-vs-serviceable"
    cfg = _base_config(
        name="REM-043 cooldown vs serviceable weapon",
        blue_units=[
            {
                "unit_type": "us_m2a3_bradley",
                "count": 1,
                "position": [1_000.0, 1_000.0, 0.0],
            }
        ],
        red_units=[
            # Distance 3,100 m: strictly outside M242 3,000 m max range; only TOW-2 (3,750 m, 30 s cooldown) reaches them.
            # Two T-72Ms guarantee a surviving high-threat T-72M on tick 2 while TOW-2 cools down.
            {
                "unit_type": "t72m",
                "count": 2,
                "position": [1_000.0, 4_100.0, 0.0],
            },
            # Distance 2,900 m: inside M242 3,000 m max range; serviceable every tick.
            {
                "unit_type": "iraqi_mtlb",
                "count": 1,
                "position": [1_000.0, 3_900.0, 0.0],
            },
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    bradley = session.context.units_by_side["blue"][0]
    t72_ids = {u.entity_id for u in session.context.units_by_side["red"] if u.unit_type == "t72m"}
    mtlb = next(u for u in session.context.units_by_side["red"] if u.unit_type == "iraqi_mtlb")

    events: list[EngagementEvent] = []
    session.context.event_bus.subscribe(EngagementEvent, events.append)

    # Tick 1: TOW-2 is ready; a T-72M is serviceable high threat and gets engaged.
    assert session.step() is False
    tick1_decision, tick1_prov = _latest_decision_and_provenance(session, bradley.entity_id)
    assert tick1_decision.target_id in t72_ids
    assert tick1_decision.weapon_id == "tow2_atgm"
    assert tick1_decision.can_engage is True
    assert tick1_prov.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert tick1_prov.selection_mode is TargetSelectionPolicyMode.THREAT_SCORED
    assert tick1_prov.threat_score_basis is ThreatScoreBasis.FULL_INFORMATION
    assert tick1_prov.serviceable_candidate_count >= 3
    assert any(
        event.attacker_id == bradley.entity_id
        and event.target_id == tick1_decision.target_id
        and event.weapon_id == "tow2_atgm"
        for event in events
    )

    # Tick 2: TOW-2 is on 30 s cooldown; surviving T-72M is TEMPORARILY_UNAVAILABLE,
    # so Bradley must select and fire on the serviceable MTLB via M242 25 mm.
    events.clear()
    assert session.step() is False
    tick2_decision, tick2_prov = _latest_decision_and_provenance(session, bradley.entity_id)
    assert tick2_decision.target_id == mtlb.entity_id
    assert tick2_decision.weapon_id == "m242_bushmaster"
    assert tick2_decision.can_engage is True
    assert tick2_prov.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert tick2_prov.temporarily_unavailable_candidate_count >= 1
    assert any(
        event.attacker_id == bradley.entity_id
        and event.target_id == mtlb.entity_id
        and event.weapon_id == "m242_bushmaster"
        for event in events
    )


def test_temporarily_unavailable_target_beats_permanently_unsupported_higher_threat() -> None:
    """An out-of-range ground threat must outrank an unsupported high-threat aircraft."""
    variant = "rem043-temp-unavailable-vs-unsupported"
    cfg = _base_config(
        name="REM-043 temp unavailable beats permanently unsupported",
        blue_units=[
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            # Aerial target: high nominal weapon range, but T-72M has no AA weapon.
            {
                "unit_type": "f16c",
                "count": 1,
                "position": [1_000.0, 3_500.0, 1_000.0],
            },
            # Ground target: outside effective range (5,500 m) -> TEMPORARILY_UNAVAILABLE.
            {
                "unit_type": "iraqi_mtlb",
                "count": 1,
                "position": [1_000.0, 6_500.0, 0.0],
            },
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    t72 = session.context.units_by_side["blue"][0]
    mtlb = next(u for u in session.context.units_by_side["red"] if u.unit_type == "iraqi_mtlb")

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, t72.entity_id)
    assert decision.target_id == mtlb.entity_id
    assert decision.target_domain is Domain.GROUND
    assert decision.disposition in {
        TargetingDisposition.OUTSIDE_EFFECTIVE_RANGE,
        TargetingDisposition.OUTSIDE_PHYSICAL_RANGE,
    }
    assert decision.engagement_solution_valid is False
    assert decision.hold_authorized is False
    assert decision.authorized_standoff_m == 0.0
    assert prov.availability_tier is TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE
    assert prov.serviceable_candidate_count == 0
    assert prov.temporarily_unavailable_candidate_count >= 1
    assert prov.permanently_unsupported_candidate_count >= 1


def test_fow_threat_scoring_does_not_leak_hidden_enemy_weapons() -> None:
    """Under FOW, mutating hidden enemy live weapons must not change shooter target score."""
    variant = "rem043-fow-no-weapon-leak"
    cfg = _base_config(
        name="REM-043 FOW threat score non-leakage",
        blue_units=[
            {
                "unit_type": "us_m1a2_sep",
                "count": 1,
                "position": [1_000.0, 1_000.0, 0.0],
            }
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [950.0, 2_500.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [1_050.0, 2_500.0, 0.0]},
        ],
        fog_of_war=True,
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    shooter = session.context.units_by_side["blue"][0]
    red_a, red_b = sorted(
        session.context.units_by_side["red"],
        key=lambda u: u.entity_id,
    )
    # Strip hidden live weapons from red_a only; under FOW this must not leak into scoring.
    session.context.unit_weapons[red_a.entity_id] = ()
    dist = math.hypot(50.0, 1_500.0)
    shooter_weapons = list(session.context.unit_weapons[shooter.entity_id])
    score_a = session.engine.battle_manager._score_target(
        shooter,
        red_a,
        dist,
        shooter_weapons,
        session.context,
    )
    score_b = session.engine.battle_manager._score_target(
        shooter,
        red_b,
        dist,
        shooter_weapons,
        session.context,
    )
    assert score_a == pytest.approx(score_b)


def test_multi_director_temporarily_range_exceeded_beats_offline_director() -> None:
    """When one director is offline and a second authored director is operational but range-limited,
    fire-control must report FIRE_CONTROL_RANGE_EXCEEDED rather than FIRE_CONTROL_SENSOR_OFFLINE.
    """
    variant = "rem043-multi-director-tier"
    cfg = _base_config(
        name="REM-043 multi-director offline vs degraded",
        era="ww2",
        date="1944-06-15T12:00:00Z",
        terrain_type="open_ocean",
        terrain_size_m=40_000.0,
        visibility_m=30_000.0,
        blue_units=[
            {"unit_type": "iowa_bb", "count": 1, "position": [2_000.0, 2_000.0, 0.0]}
        ],
        red_units=[
            {"unit_type": "shokaku_cv", "count": 1, "position": [2_000.0, 6_000.0, 0.0]}
        ],
    )
    session = _build(
        _prepare(cfg, variant_id=variant, source_label=WW2_SOURCE_LABEL),
        variant_id=variant,
        seed=130,
        engagement_range_m=30_000.0,
    )
    _disable_all_weapons(session, "red")
    iowa = session.context.units_by_side["blue"][0]
    for attachment in session.context.unit_weapons[iowa.entity_id]:
        if attachment.mount_id != "main_battery_16in" and attachment.weapon.equipment is not None:
            attachment.weapon.equipment.operational = False
    main_directors = [
        sensor
        for sensor in session.context.unit_sensor_attachments[iowa.entity_id]
        if "main_battery_16in" in sensor.directed_mount_ids
    ]
    assert len(main_directors) == 2
    main_directors[0].sensor.equipment.operational = False
    main_directors[1].sensor.equipment.condition = 0.05

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, iowa.entity_id)
    assert decision.disposition is TargetingDisposition.FIRE_CONTROL_RANGE_EXCEEDED
    assert decision.engagement_solution_valid is False
    assert decision.hold_authorized is False
    assert prov.availability_tier is TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE


def test_empty_ammo_and_offline_director_conflict_selects_serviceable_target_and_affects_movement() -> None:
    """Empty TOW-2 ammo or offline IBAS must select serviceable M242 target; all-empty advances."""
    variant = "rem043-ammo-director-movement"
    cfg = _base_config(
        name="REM-043 ammo and director conflict with movement control",
        date="2025-06-21T02:00:00Z",
        visibility_m=400.0,
        hold_blue=False,
        hold_red=True,
        blue_units=[
            {
                "unit_type": "us_m2a3_bradley",
                "count": 1,
                "position": [1_000.0, 1_000.0, 0.0],
            }
        ],
        red_units=[
            # High-threat T-72M at 3,400 m (only TOW-2 reaches it; M242 max range 3,000 m)
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 4_400.0, 0.0]},
            # Lower-threat MTLB at 1,500 m (serviceable by M242 + CIV)
            {"unit_type": "iraqi_mtlb", "count": 1, "position": [1_000.0, 2_500.0, 0.0]},
        ],
    )
    prepared = _prepare(cfg, variant_id=variant)

    # Control A: TOW-2 out of ammo, M242 loaded -> selects MTLB, holds standoff, fires M242.
    sess_a = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(sess_a, "red")
    bradley_a = sess_a.context.units_by_side["blue"][0]
    mtlb_a = next(u for u in sess_a.context.units_by_side["red"] if u.unit_type == "iraqi_mtlb")
    for w in sess_a.context.unit_weapons[bradley_a.entity_id]:
        if w.weapon.weapon_id == "tow2_atgm":
            _empty_weapon_ammo(w)
    events_a: list[EngagementEvent] = []
    sess_a.context.event_bus.subscribe(EngagementEvent, events_a.append)
    assert sess_a.step() is False
    dec_a, prov_a = _latest_decision_and_provenance(sess_a, bradley_a.entity_id)
    assert dec_a.target_id == mtlb_a.entity_id
    assert dec_a.weapon_id == "m242_bushmaster"
    assert dec_a.can_engage is True
    # M242 lacks an authored effective_range_m (legacy 80% derived), so can_engage is True
    # while standoff hold remains gated by EFFECTIVE_RANGE_UNKNOWN.
    assert dec_a.disposition is TargetingDisposition.EFFECTIVE_RANGE_UNKNOWN
    assert prov_a.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert any(
        e.attacker_id == bradley_a.entity_id and e.target_id == mtlb_a.entity_id and e.weapon_id == "m242_bushmaster"
        for e in events_a
    )

    # Control B: IBAS offline (blocks TOW-2), CIV online (directs M242) -> selects MTLB via CIV + M242.
    sess_b = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(sess_b, "red")
    bradley_b = sess_b.context.units_by_side["blue"][0]
    mtlb_b = next(u for u in sess_b.context.units_by_side["red"] if u.unit_type == "iraqi_mtlb")
    for s in sess_b.context.unit_sensor_attachments[bradley_b.entity_id]:
        if s.director_id == "ibas_gunner_sight":
            s.sensor.equipment.operational = False
    events_b: list[EngagementEvent] = []
    sess_b.context.event_bus.subscribe(EngagementEvent, events_b.append)
    assert sess_b.step() is False
    dec_b, prov_b = _latest_decision_and_provenance(sess_b, bradley_b.entity_id)
    assert dec_b.target_id == mtlb_b.entity_id
    assert dec_b.weapon_id == "m242_bushmaster"
    assert dec_b.can_engage is True
    assert prov_b.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert any(
        e.attacker_id == bradley_b.entity_id and e.target_id == mtlb_b.entity_id and e.weapon_id == "m242_bushmaster"
        for e in events_b
    )

    # Control C: ALL weapons empty -> PERMANENTLY_UNSUPPORTED (NO_FIREABLE_AMMUNITION), advances, zero fire!
    sess_c = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(sess_c, "red")
    bradley_c = sess_c.context.units_by_side["blue"][0]
    for w in sess_c.context.unit_weapons[bradley_c.entity_id]:
        _empty_weapon_ammo(w)
    events_c: list[EngagementEvent] = []
    sess_c.context.event_bus.subscribe(EngagementEvent, events_c.append)
    pos_before_c = bradley_c.position
    assert sess_c.step() is False
    dec_c, prov_c = _latest_decision_and_provenance(sess_c, bradley_c.entity_id)
    obs_c = sess_c.context.movement_diagnostics.get_unit(bradley_c.entity_id).recent_observations[-1]
    assert dec_c.disposition is TargetingDisposition.NO_FIREABLE_AMMUNITION
    assert dec_c.can_engage is False
    assert dec_c.can_hold is False
    assert obs_c.reason is MovementReason.MOVED
    assert bradley_c.position.northing > pos_before_c.northing
    assert prov_c.availability_tier is TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED
    assert prov_c.weapon_range_m == 0.0
    assert prov_c.pk_component == 0.0
    assert prov_c.composite_score == 0.0
    assert [e for e in events_c if e.attacker_id == bradley_c.entity_id] == []


def test_offline_primary_weapon_falls_back_to_serviceable_secondary_target() -> None:
    """When primary 120 mm gun is offline, Challenger 2 engages the closer coax-serviceable target."""
    variant = "rem043-offline-primary-weapon"
    cfg = _base_config(
        name="REM-043 offline primary weapon vs serviceable coax target",
        blue_units=[
            {"unit_type": "challenger2", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            # High-threat T-72M at 2,400 m (outside M240 1,800 m coax range)
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 3_400.0, 0.0]},
            # Lower-threat BTR-80 at 1,200 m (inside M240 1,800 m coax range)
            {"unit_type": "btr80", "count": 1, "position": [1_000.0, 2_200.0, 0.0]},
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    chally = session.context.units_by_side["blue"][0]
    btr80 = next(u for u in session.context.units_by_side["red"] if u.unit_type == "btr80")
    for w in session.context.unit_weapons[chally.entity_id]:
        if w.weapon.weapon_id == "l30a1_120mm" and w.weapon.equipment is not None:
            w.weapon.equipment.operational = False
    events: list[EngagementEvent] = []
    session.context.event_bus.subscribe(EngagementEvent, events.append)

    assert session.step() is False
    dec, prov = _latest_decision_and_provenance(session, chally.entity_id)
    assert dec.target_id == btr80.entity_id
    assert dec.weapon_id == "m240_762mm"
    assert dec.can_engage is True
    assert prov.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert prov.serviceable_candidate_count >= 1
    assert prov.temporarily_unavailable_candidate_count >= 1
    assert prov.evaluated_candidate_count == (
        prov.serviceable_candidate_count
        + prov.temporarily_unavailable_candidate_count
        + prov.permanently_unsupported_candidate_count
    )
    assert any(
        e.attacker_id == chally.entity_id and e.target_id == btr80.entity_id and e.weapon_id == "m240_762mm"
        for e in events
    )


def test_degraded_and_blind_sensor_controls_change_target_movement_and_fire() -> None:
    """Degraded sensor drops out-of-reach high threat to serviceable closer target (holds standoff);
    blind sensor yields NO_CONTACT and advances without firing."""
    variant = "rem043-degraded-blind-sensor"
    cfg = _base_config(
        name="REM-043 degraded and blind sensor controls",
        date="2025-06-21T02:00:00Z",
        visibility_m=400.0,
        hold_blue=False,
        hold_red=True,
        blue_units=[
            # Challenger 2 has authored l30a1_120mm effective_range_m=3000.0 + togs_ii_sight (4000 m thermal)
            {"unit_type": "challenger2", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 3_600.0, 0.0]},
            {"unit_type": "bmp2", "count": 1, "position": [1_000.0, 2_400.0, 0.0]},
        ],
    )
    prepared = _prepare(cfg, variant_id=variant)

    # Degraded thermal sight (condition=0.5 -> 2,000 m): T-72M at 2,600 m unreachable,
    # BMP-2 at 1,400 m is completely serviceable -> holds standoff and fires L30A1.
    sess_deg = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(sess_deg, "red")
    chally_deg = sess_deg.context.units_by_side["blue"][0]
    bmp_deg = next(u for u in sess_deg.context.units_by_side["red"] if u.unit_type == "bmp2")
    for s in sess_deg.context.unit_sensor_attachments[chally_deg.entity_id]:
        s.sensor.equipment.condition = 0.5
    events_deg: list[EngagementEvent] = []
    sess_deg.context.event_bus.subscribe(EngagementEvent, events_deg.append)
    pos_before_deg = chally_deg.position
    assert sess_deg.step() is False
    dec_deg, prov_deg = _latest_decision_and_provenance(sess_deg, chally_deg.entity_id)
    obs_deg = sess_deg.context.movement_diagnostics.get_unit(chally_deg.entity_id).recent_observations[-1]
    assert dec_deg.target_id == bmp_deg.entity_id
    assert dec_deg.weapon_id == "l30a1_120mm"
    assert dec_deg.disposition is TargetingDisposition.VALID_STANDOFF_HOLD
    assert dec_deg.can_engage is True
    assert dec_deg.can_hold is True
    assert obs_deg.reason is MovementReason.ENGINE_WEAPON_STANDOFF
    assert chally_deg.position == pos_before_deg
    assert prov_deg.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert any(
        e.attacker_id == chally_deg.entity_id and e.target_id == bmp_deg.entity_id and e.weapon_id == "l30a1_120mm"
        for e in events_deg
    )

    # Blind sensors (operational=False) -> NO_CONTACT / NO_SOLUTION -> advances, zero engagements.
    sess_blind = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(sess_blind, "red")
    chally_blind = sess_blind.context.units_by_side["blue"][0]
    for s in sess_blind.context.unit_sensor_attachments[chally_blind.entity_id]:
        s.sensor.equipment.operational = False
    events_blind: list[EngagementEvent] = []
    sess_blind.context.event_bus.subscribe(EngagementEvent, events_blind.append)
    pos_before = chally_blind.position
    assert sess_blind.step() is False
    dec_blind, prov_blind = _latest_decision_and_provenance(sess_blind, chally_blind.entity_id)
    obs_blind = sess_blind.context.movement_diagnostics.get_unit(chally_blind.entity_id).recent_observations[-1]
    assert dec_blind.disposition is TargetingDisposition.NO_CONTACT
    assert dec_blind.target_id is None
    assert dec_blind.can_engage is False
    assert dec_blind.can_hold is False
    assert obs_blind.reason is MovementReason.MOVED
    assert chally_blind.position.northing > pos_before.northing
    assert prov_blind.availability_tier is TargetingAvailabilityTier.NO_SOLUTION
    assert prov_blind.threat_score_basis is ThreatScoreBasis.NONE
    assert prov_blind.evaluated_candidate_count == 0
    assert [e for e in events_blind if e.attacker_id == chally_blind.entity_id] == []


@pytest.mark.parametrize("selection_mode", ("threat_scored", "closest", "nearest"))
def test_domain_mismatch_higher_and_closer_threat_yields_to_serviceable_target(
    selection_mode: str,
) -> None:
    """Across all selection modes, a closer higher-threat aircraft cannot displace a serviceable ground target."""
    variant = f"rem043-domain-mismatch-{selection_mode}"
    cfg = _base_config(
        name=f"REM-043 domain mismatch ({selection_mode})",
        target_selection_mode=selection_mode,
        blue_units=[
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            # Closer AND higher threat, but AERIAL (TARGET_DOMAIN_UNSUPPORTED for T-72M).
            {"unit_type": "f16c", "count": 1, "position": [1_000.0, 2_000.0, 500.0]},
            # Farther ground target, completely SERVICEABLE by T-72M 125 mm.
            {"unit_type": "iraqi_mtlb", "count": 1, "position": [1_000.0, 2_800.0, 0.0]},
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    t72 = session.context.units_by_side["blue"][0]
    mtlb = next(u for u in session.context.units_by_side["red"] if u.unit_type == "iraqi_mtlb")
    events: list[EngagementEvent] = []
    session.context.event_bus.subscribe(EngagementEvent, events.append)

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, t72.entity_id)
    assert decision.target_id == mtlb.entity_id
    assert decision.target_domain is Domain.GROUND
    assert decision.can_engage is True
    assert prov.availability_tier is TargetingAvailabilityTier.SERVICEABLE
    assert prov.selection_mode is TargetSelectionPolicyMode(selection_mode)
    assert prov.serviceable_candidate_count >= 1
    assert prov.permanently_unsupported_candidate_count >= 1
    assert any(
        e.attacker_id == t72.entity_id and e.target_id == mtlb.entity_id
        for e in events
    )


def test_all_unsupported_domain_yields_explicit_non_authorizing_outcome() -> None:
    """When only unsupported domain targets exist, decision is explicit PERMANENTLY_UNSUPPORTED with zero fire."""
    variant = "rem043-all-unsupported"
    cfg = _base_config(
        name="REM-043 all unsupported domain explicit outcome",
        hold_blue=False,
        blue_units=[
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            {"unit_type": "f16c", "count": 1, "position": [1_000.0, 2_500.0, 800.0]},
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    t72 = session.context.units_by_side["blue"][0]
    events: list[EngagementEvent] = []
    session.context.event_bus.subscribe(EngagementEvent, events.append)

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, t72.entity_id)
    assert decision.disposition is TargetingDisposition.TARGET_DOMAIN_UNSUPPORTED
    assert decision.engagement_solution_valid is False
    assert decision.hold_authorized is False
    assert decision.authorized_standoff_m == 0.0
    assert prov.availability_tier is TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED
    assert prov.serviceable_candidate_count == 0
    assert prov.temporarily_unavailable_candidate_count == 0
    assert prov.permanently_unsupported_candidate_count >= 1
    assert prov.weapon_range_m == 0.0
    assert prov.pk_component == 0.0
    assert prov.composite_score == 0.0
    assert [e for e in events if e.attacker_id == t72.entity_id] == []


def test_deterministic_ties_and_reordered_roster_invariance_preserve_rng() -> None:
    """Reordering runtime unit lists produces bit-for-bit identical decisions, provenance, and RNG."""
    variant = "rem043-reordered-roster-invariance"
    cfg = _base_config(
        name="REM-043 reordered roster invariance",
        blue_units=[
            {"unit_type": "us_m1a2_sep", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            # Tied identical T-72M targets at exact same distance + unsupported F-16C.
            {"unit_type": "t72m", "count": 1, "position": [900.0, 2_500.0, 0.0]},
            {"unit_type": "t72m", "count": 1, "position": [1_100.0, 2_500.0, 0.0]},
            {"unit_type": "f16c", "count": 1, "position": [1_000.0, 2_200.0, 600.0]},
        ],
    )
    prepared = _prepare(cfg, variant_id=variant)

    def _run(*, reverse_roster: bool) -> dict[str, Any]:
        session = _build(prepared, variant_id=variant, seed=130)
        _disable_all_weapons(session, "red")
        if reverse_roster:
            session.context.units_by_side["red"].reverse()
        shooter = session.context.units_by_side["blue"][0]
        assert session.step() is False
        dec, prov = _latest_decision_and_provenance(session, shooter.entity_id)
        return {
            "decision": dec,
            "provenance": prov,
            "rng": copy.deepcopy(session.context.rng_manager.get_state()),
            "checkpoint": session.engine.checkpoint(),
        }

    forward = _run(reverse_roster=False)
    reversed_run = _run(reverse_roster=True)
    assert forward["decision"] == reversed_run["decision"]
    assert forward["provenance"] == reversed_run["provenance"]
    assert forward["rng"] == reversed_run["rng"]
    assert forward["decision"].target_id == "red_t72m_0000"
    assert forward["provenance"].availability_tier is TargetingAvailabilityTier.SERVICEABLE


def test_fow_production_scoring_and_privileged_exposure_zero_side_fow_leak() -> None:
    """Production FOW run emits FOW_CONTACT_* provenance at privileged root only; SIDE_FOW stays clean."""
    variant = "rem043-fow-production-exposure"
    cfg = _base_config(
        name="REM-043 FOW production exposure and non-leakage",
        fog_of_war=True,
        blue_units=[
            {"unit_type": "challenger2", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [950.0, 2_200.0, 0.0]},
            {"unit_type": "bmp2", "count": 1, "position": [1_050.0, 2_200.0, 0.0]},
        ],
    )
    prepared = _prepare(cfg, variant_id=variant)
    session = _build(prepared, variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    chally = session.context.units_by_side["blue"][0]
    assert session.step() is False
    dec, prov = _latest_decision_and_provenance(session, chally.entity_id)
    assert dec.fog_of_war_enabled is True
    assert prov.fog_of_war_enabled is True
    assert prov.threat_score_basis in {
        ThreatScoreBasis.FOW_CONTACT_DETECTED,
        ThreatScoreBasis.FOW_CONTACT_CLASSIFIED,
        ThreatScoreBasis.FOW_CONTACT_IDENTIFIED,
    }
    assert prov.threat_score_basis is not ThreatScoreBasis.FULL_INFORMATION

    tick = int(session.context.clock.tick_count)
    bundle = capture_targeting_exposure(
        engine_tick=tick,
        runtime=session.context.tactical_targeting,
        fog_of_war=session.context.fog_of_war,
        fog_of_war_enabled=True,
        viewer_sides=("blue", "red"),
    )
    assert len(bundle.privileged_selection_provenance) == len(bundle.privileged.decisions)
    assert any(p.shooter_id == chally.entity_id and p == prov for p in bundle.privileged_selection_provenance)

    unit_frames = [
        {"id": unit.entity_id, "side": unit.side}
        for side_units in session.context.units_by_side.values()
        for unit in side_units
    ]
    wire = bundle.to_wire(unit_frames=unit_frames, fog_of_war_enabled=True)
    wire["tick"] = tick
    wire["units"] = unit_frames
    assert "privileged_selection_provenance" in wire
    decoded = decode_stored_targeting_exposure(engine_tick=tick, stored_frame=wire)
    assert decoded.bundle.privileged_selection_provenance == bundle.privileged_selection_provenance

    side_fow_json = json.dumps(wire["side_fow"], sort_keys=True)
    for forbidden in (
        "privileged_selection_provenance",
        "threat_score_basis",
        "threat_component",
        "pk_component",
        "value_component",
        "composite_score",
        "weapon_range_m",
        "evaluated_candidate_count",
        "l30a1_120mm",
    ):
        assert forbidden not in side_fow_json
    blue_side_fow_json = json.dumps(wire["side_fow"]["blue"], sort_keys=True)
    for enemy_entity_id in ("red_t72m_0000", "red_bmp2_0001"):
        assert enemy_entity_id not in blue_side_fow_json


def test_out_of_physical_range_directed_weapon_beats_offline_director_primary() -> None:
    """An operational weapon with an active director that is only out of physical range
    (TEMPORARILY_UNAVAILABLE) must beat a higher-fit weapon whose director is offline
    (PERMANENTLY_UNSUPPORTED).
    """
    variant = "rem043-out-of-range-directed-beats-offline-director"
    cfg = _base_config(
        name="REM-043 out-of-range directed weapon beats offline director primary",
        date="2025-06-21T02:00:00Z",
        visibility_m=400.0,
        blue_units=[
            {"unit_type": "us_m2a3_bradley", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            # Distance 3,200 m: outside M242 3,000 m physical max range (CIV operational -> 4,000 m),
            # inside TOW-2 3,750 m max range (IBAS offline -> FIRE_CONTROL_SENSOR_OFFLINE).
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 4_200.0, 0.0]},
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    bradley = session.context.units_by_side["blue"][0]
    for sensor in session.context.unit_sensor_attachments[bradley.entity_id]:
        if sensor.director_id == "ibas_gunner_sight":
            sensor.sensor.equipment.operational = False

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, bradley.entity_id)
    assert decision.weapon_id == "m242_bushmaster"
    assert decision.disposition is TargetingDisposition.OUTSIDE_PHYSICAL_RANGE
    assert decision.engagement_solution_valid is False
    assert decision.hold_authorized is False
    assert decision.authorized_standoff_m == 0.0
    assert prov.availability_tier is TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE
    assert prov.weapon_range_m == pytest.approx(3_000.0)


def test_reserved_weapon_temporarily_unavailable_beats_offline_director_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reserved weapon (WEAPON_RESERVED, TEMPORARILY_UNAVAILABLE) must beat a weapon whose
    director is offline (PERMANENTLY_UNSUPPORTED), while yielding to any SERVICEABLE weapon.
    """
    variant = "rem043-reserved-weapon-tier-dominance"
    cfg = _base_config(
        name="REM-043 reserved weapon beats offline director primary",
        date="2025-06-21T02:00:00Z",
        visibility_m=400.0,
        blue_units=[
            {"unit_type": "us_m2a3_bradley", "count": 1, "position": [1_000.0, 1_000.0, 0.0]}
        ],
        red_units=[
            {"unit_type": "t72m", "count": 1, "position": [1_000.0, 2_500.0, 0.0]},
        ],
    )
    session = _build(_prepare(cfg, variant_id=variant), variant_id=variant, seed=130)
    _disable_all_weapons(session, "red")
    bradley = session.context.units_by_side["blue"][0]
    for sensor in session.context.unit_sensor_attachments[bradley.entity_id]:
        if sensor.director_id == "ibas_gunner_sight":
            sensor.sensor.equipment.operational = False
    m242 = next(
        w
        for w in session.context.unit_weapons[bradley.entity_id]
        if w.weapon.weapon_id == "m242_bushmaster"
    )
    for w in session.context.unit_weapons[bradley.entity_id]:
        if w.weapon.weapon_id == "m240_762mm" and w.weapon.equipment is not None:
            w.weapon.equipment.operational = False

    assert session.context.indirect_fire_engine is not None
    monkeypatch.setattr(
        session.context.indirect_fire_engine,
        "is_attachment_reserved",
        lambda unit_id, source_equipment_index, weapon_id: (
            unit_id == bradley.entity_id
            and source_equipment_index == m242.source_equipment_index
            and weapon_id == "m242_bushmaster"
        ),
    )

    assert session.step() is False
    decision, prov = _latest_decision_and_provenance(session, bradley.entity_id)
    assert decision.weapon_id == "m242_bushmaster"
    assert decision.disposition is TargetingDisposition.WEAPON_RESERVED
    assert decision.engagement_solution_valid is False
    assert decision.hold_authorized is False
    assert decision.authorized_standoff_m == 0.0
    assert prov.availability_tier is TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE
    assert prov.weapon_range_m == pytest.approx(3_000.0)
