"""Production behavioral proofs for authored weapon-mount and director topology.

Every test runs through the production ``SimulationRuntimeFactory`` ->
``PreparedScenario.build`` -> ``RuntimeSession`` -> ``SimulationEngine``
pipeline with strict catalog, loadout, targeting, and provenance validation.
"""

from __future__ import annotations

import copy
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any

from stochastic_warfare.combat.events import AmmoExpendedEvent, EngagementEvent
from stochastic_warfare.core.types import ModuleId, Position
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.unit_classes.aerial import (
    AirPosture,
    FlightState,
)
from stochastic_warfare.simulation.aggregation import (
    AggregationConfig,
    AggregationEngine,
)
from stochastic_warfare.simulation.battle import BattleManager
from stochastic_warfare.simulation.campaign import CampaignConfig
from stochastic_warfare.simulation.loadouts import (
    SensorTargetingClass,
    sensor_targeting_class,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    PreparedScenario,
    RuntimeSession,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.scenario_config import CampaignScenarioConfig
from stochastic_warfare.simulation.tactical_targeting import (
    FireControlSource,
    TacticalTargetingDecision,
    TargetingDisposition,
)
from stochastic_warfare.simulation.targeting_exposure import (
    TargetingExposureScope,
    capture_targeting_exposure,
)


DATA_DIR = Path(__file__).resolve().parents[3] / "data"
VARIANT_ID = "rem042"


def _prepare_scenario(
    *,
    name: str,
    era: str,
    date: str,
    terrain_type: str,
    sides: list[dict[str, Any]],
    visibility_m: float = 15_000.0,
    width_m: float = 40_000.0,
    height_m: float = 20_000.0,
    strategic_s: float = 3_600.0,
    operational_s: float = 300.0,
    tactical_s: float = 5.0,
    fog_of_war: bool = False,
    reinforcements: list[dict[str, Any]] | None = None,
    source_label: str = "rem042-mount-director",
) -> PreparedScenario:
    payload: dict[str, Any] = {
        "name": name,
        "date": date,
        "duration_hours": 1.0,
        "era": era,
        "tick_resolution": {
            "strategic_s": strategic_s,
            "operational_s": operational_s,
            "tactical_s": tactical_s,
        },
        "weather_conditions": {
            "visibility_m": visibility_m,
            "precipitation": "none",
            "sea_state": 2,
        },
        "terrain": {
            "width_m": width_m,
            "height_m": height_m,
            "cell_size_m": 100.0,
            "terrain_type": terrain_type,
        },
        "deployment": {"mode": "manual"},
        "sides": sides,
        "objectives": [
            {
                "objective_id": "obj_center",
                "position": [width_m * 0.5, height_m * 0.5],
                "radius_m": 500.0,
                "type": "territory",
            },
        ],
        "victory_conditions": [{"type": "time_expired"}],
        "calibration_overrides": {
            "defensive_sides": [],
            "enable_fog_of_war": fog_of_war,
            "enable_sensing_aware_standoff": True,
            "target_selection_mode": "closest",
        },
    }
    if reinforcements is not None:
        payload["reinforcements"] = reinforcements
    config = CampaignScenarioConfig.model_validate(payload)
    return SimulationRuntimeFactory().prepare_config(
        config,
        DATA_DIR,
        (AnalysisVariant(variant_id=VARIANT_ID),),
        source_label=source_label,
    )


def _build_session(
    prepared: PreparedScenario,
    *,
    seed: int = 4201,
    max_ticks: int = 20,
    agg_config: AggregationConfig | None = None,
    enable_strategic_movement: bool = False,
    engagement_detection_range_m: float = 20_000.0,
) -> RuntimeSession:
    session = prepared.build(
        VARIANT_ID,
        seed=seed,
        max_ticks=max_ticks,
        strict_mode=True,
        campaign_config=CampaignConfig(
            enable_strategic_movement=enable_strategic_movement,
            engagement_detection_range_m=engagement_detection_range_m,
        ),
    )
    if agg_config is not None:
        ctx = session.context
        ctx.aggregation_engine = AggregationEngine(
            config=agg_config,
            rng=ctx.rng_manager.get_stream(ModuleId.CORE),
            event_bus=ctx.event_bus,
        )
    return session


def _run_tactical_tick(
    session: RuntimeSession,
) -> tuple[list[EngagementEvent], list[AmmoExpendedEvent]]:
    engagements: list[EngagementEvent] = []
    ammo_events: list[AmmoExpendedEvent] = []
    session.context.event_bus.subscribe(EngagementEvent, engagements.append)
    session.context.event_bus.subscribe(AmmoExpendedEvent, ammo_events.append)
    session.engine.step()
    return engagements, ammo_events


def _disable_equipment_by_name(unit: Unit, name: str) -> None:
    matched = [item for item in unit.equipment if item.name == name]
    assert matched, f"{unit.unit_type} missing expected equipment {name!r}"
    for item in matched:
        item.operational = False


def _latest_decision(
    session: RuntimeSession,
    shooter_id: str,
) -> TacticalTargetingDecision | None:
    for picture in session.context.tactical_targeting.latest_pictures():
        decision = picture.decision_for(shooter_id)
        if decision is not None:
            return decision
    return None


def test_modern_iowa_bb_cross_director_isolation_and_observable_engagement() -> None:
    """Mk 37 GFCS directs 5-inch/38 only and never steals 16-inch/50 when Mk 38 fails."""
    prepared = _prepare_scenario(
        name="Modern Iowa Mk 38 vs Mk 37 isolation",
        era="modern",
        date="1991-02-04T12:00:00Z",
        terrain_type="open_ocean",
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "iowa_bb",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "iowa_bb",
                        "count": 1,
                        "position": [6_000.0, 5_000.0, 0.0],
                    },
                ],
            },
        ],
    )

    # Case A: All directors operational -> engages with 16-inch/50 via Mk 38 GFCS.
    session_all = _build_session(prepared, seed=4201)
    iowa_all = session_all.context.units_by_side["blue"][0]
    weapons_all = {
        w.mount_id: w for w in session_all.context.unit_weapons[iowa_all.entity_id]
    }
    directors_all = {
        s.director_id: s
        for s in session_all.context.unit_sensor_attachments[iowa_all.entity_id]
        if s.director_id is not None
    }
    assert directors_all["mk38_gfcs"].directed_mount_ids == ("main_battery_16in",)
    assert directors_all["mk37_gfcs"].directed_mount_ids == ("secondary_battery_5in",)
    assert directors_all["mk37_gfcs"].directs_weapon(weapons_all["main_battery_16in"]) is False
    assert directors_all["mk37_gfcs"].directs_weapon(weapons_all["secondary_battery_5in"]) is True

    eng_all, ammo_all = _run_tactical_tick(session_all)
    dec_all = _latest_decision(session_all, iowa_all.entity_id)
    assert dec_all is not None
    assert dec_all.engagement_solution_valid is True
    assert dec_all.weapon_id == "16in50_naval"
    assert dec_all.weapon_source_equipment_index == weapons_all["main_battery_16in"].source_equipment_index
    assert dec_all.fire_control_source is FireControlSource.SENSOR_ATTACHMENT
    assert dec_all.fire_control_sensor_source_equipment_index == (
        directors_all["mk38_gfcs"].source_equipment_index
    )
    iowa_eng_all = [e for e in eng_all if e.attacker_id == iowa_all.entity_id]
    assert iowa_eng_all and any(e.weapon_id == "16in50_naval" for e in iowa_eng_all)
    assert any(
        a.unit_id == iowa_all.entity_id and "16in" in a.ammo_type
        for a in ammo_all
    )

    # Case B: Mk 38 GFCS offline -> 16-inch/50 rejected; falls back to 5-inch/38 via Mk 37 GFCS.
    session_mk38_down = _build_session(prepared, seed=4201)
    iowa_b = session_mk38_down.context.units_by_side["blue"][0]
    _disable_equipment_by_name(iowa_b, "Mk 38 GFCS with Mk 13 Fire Control Radar")
    weapons_b = {
        w.mount_id: w for w in session_mk38_down.context.unit_weapons[iowa_b.entity_id]
    }
    directors_b = {
        s.director_id: s
        for s in session_mk38_down.context.unit_sensor_attachments[iowa_b.entity_id]
        if s.director_id is not None
    }
    eng_b, ammo_b = _run_tactical_tick(session_mk38_down)
    dec_b = _latest_decision(session_mk38_down, iowa_b.entity_id)
    assert dec_b is not None
    assert dec_b.engagement_solution_valid is True
    assert dec_b.weapon_id == "mk38_5in38"
    assert dec_b.weapon_source_equipment_index == weapons_b["secondary_battery_5in"].source_equipment_index
    assert dec_b.fire_control_sensor_source_equipment_index == (
        directors_b["mk37_gfcs"].source_equipment_index
    )
    iowa_eng_b = [e for e in eng_b if e.attacker_id == iowa_b.entity_id]
    assert iowa_eng_b
    assert all(e.weapon_id != "16in50_naval" for e in iowa_eng_b)
    assert any(e.weapon_id == "mk38_5in38" for e in iowa_eng_b)
    assert any(
        a.unit_id == iowa_b.entity_id and a.ammo_type.startswith("mk38_5in38")
        for a in ammo_b
    )
    assert all(
        "16in" not in a.ammo_type
        for a in ammo_b
        if a.unit_id == iowa_b.entity_id
    )

    # Case C: Mk 38 GFCS offline AND 5-inch/38 + Harpoon + Phalanx offline, Mk 37 still online ->
    # 16-inch/50 MUST fail closed (FIRE_CONTROL_SENSOR_OFFLINE) and NEVER steal Mk 37 GFCS!
    session_cross_block = _build_session(prepared, seed=4201)
    iowa_c = session_cross_block.context.units_by_side["blue"][0]
    _disable_equipment_by_name(iowa_c, "Mk 38 GFCS with Mk 13 Fire Control Radar")
    _disable_equipment_by_name(iowa_c, "5 inch/38 Mk 12 Gun")
    _disable_equipment_by_name(iowa_c, "Mk 141 Harpoon Quad Launchers (x4)")
    _disable_equipment_by_name(iowa_c, "Mk 15 Phalanx CIWS")
    eng_c, ammo_c = _run_tactical_tick(session_cross_block)
    dec_c = _latest_decision(session_cross_block, iowa_c.entity_id)
    assert dec_c is not None
    assert dec_c.engagement_solution_valid is False
    assert dec_c.disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert dec_c.weapon_id == "16in50_naval"
    assert [e for e in eng_c if e.attacker_id == iowa_c.entity_id] == []
    assert [a for a in ammo_c if a.unit_id == iowa_c.entity_id] == []


def test_modern_bradley_civ_directs_25mm_only_and_rejects_tow2_when_ibas_offline() -> None:
    """Bradley CIV can direct M242 25mm autocannon but never TOW-2 ATGM (IBAS-only)."""
    prepared = _prepare_scenario(
        name="Modern M2A3 Bradley IBAS vs CIV isolation",
        era="modern",
        date="2003-04-05T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,  # Forces thermal fire control beyond 400 m visual limit
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_m2a3_bradley",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 1,
                        "position": [2_000.0, 7_500.0, 0.0],
                    },
                ],
            },
        ],
    )

    # Case A: IBAS offline, M242 online -> CIV directs M242 25mm (within 2,500 m effective range).
    session_m242 = _build_session(prepared, seed=4202)
    bradley_a = session_m242.context.units_by_side["blue"][0]
    _disable_equipment_by_name(bradley_a, "IBAS Thermal Sight")
    directors_a = {
        s.director_id: s
        for s in session_m242.context.unit_sensor_attachments[bradley_a.entity_id]
        if s.director_id is not None
    }
    eng_a, _ = _run_tactical_tick(session_m242)
    dec_a = _latest_decision(session_m242, bradley_a.entity_id)
    assert dec_a is not None
    assert dec_a.engagement_solution_valid is True
    assert dec_a.weapon_id == "m242_bushmaster"
    assert dec_a.fire_control_sensor_source_equipment_index == (
        directors_a["civ_commander_sight"].source_equipment_index
    )
    assert any(
        e.attacker_id == bradley_a.entity_id and e.weapon_id == "m242_bushmaster"
        for e in eng_a
    )

    # Case B: IBAS offline AND M242 offline, CIV online -> TOW-2 CANNOT steal CIV!
    session_tow_blocked = _build_session(prepared, seed=4202)
    bradley_b = session_tow_blocked.context.units_by_side["blue"][0]
    _disable_equipment_by_name(bradley_b, "IBAS Thermal Sight")
    _disable_equipment_by_name(bradley_b, "M242 25mm Chain Gun")
    eng_b, ammo_b = _run_tactical_tick(session_tow_blocked)
    dec_b = _latest_decision(session_tow_blocked, bradley_b.entity_id)
    assert dec_b is not None
    assert dec_b.engagement_solution_valid is False
    assert dec_b.disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert dec_b.weapon_id == "tow2_atgm"
    assert [e for e in eng_b if e.attacker_id == bradley_b.entity_id] == []
    assert [a for a in ammo_b if a.unit_id == bradley_b.entity_id] == []


def test_modern_idf_egoz_handheld_mars_never_directs_javelin() -> None:
    """Explicit zero-mount handheld Elbit MARS viewer never substitutes for Javelin CLU."""
    prepared = _prepare_scenario(
        name="IDF Egoz Javelin CLU vs handheld MARS",
        era="modern",
        date="2006-07-26T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "idf_egoz_team",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 1,
                        "position": [2_000.0, 6_500.0, 0.0],
                    },
                ],
            },
        ],
    )

    # Case A: Javelin CLU thermal sight operational -> engages Javelin at 1,500 m.
    session_ok = _build_session(prepared, seed=4203)
    egoz_ok = session_ok.context.units_by_side["blue"][0]
    eng_ok, ammo_ok = _run_tactical_tick(session_ok)
    dec_ok = _latest_decision(session_ok, egoz_ok.entity_id)
    assert dec_ok is not None
    assert dec_ok.engagement_solution_valid is True
    assert dec_ok.weapon_id == "javelin_clm"
    assert any(e.attacker_id == egoz_ok.entity_id and e.weapon_id == "javelin_clm" for e in eng_ok)
    assert any(a.unit_id == egoz_ok.entity_id and "javelin" in a.ammo_type for a in ammo_ok)

    # Case B: Javelin CLU sight offline, handheld MARS viewer online -> Javelin blocked!
    session_off = _build_session(prepared, seed=4203)
    egoz_off = session_off.context.units_by_side["blue"][0]
    _disable_equipment_by_name(egoz_off, "Javelin CLU Thermal Sight")
    eng_off, ammo_off = _run_tactical_tick(session_off)
    dec_off = _latest_decision(session_off, egoz_off.entity_id)
    assert dec_off is not None
    assert dec_off.engagement_solution_valid is False
    assert dec_off.disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert dec_off.weapon_id == "javelin_clm"
    assert [e for e in eng_off if e.attacker_id == egoz_off.entity_id] == []
    assert [a for a in ammo_off if a.unit_id == egoz_off.entity_id] == []


def test_ww2_naval_directors_reject_unbound_secondary_and_light_aa_mounts() -> None:
    """WW2 main-battery / heavy-AA directors never direct unbound secondary or light AA mounts."""
    # 1. WW2 Iowa: 16-inch offline -> 5-inch/38 cannot steal Mk 38 optical or Mk 13 FC radar.
    prep_iowa = _prepare_scenario(
        name="WW2 Iowa main director vs secondary battery",
        era="ww2",
        date="1944-06-19T12:00:00Z",
        terrain_type="open_ocean",
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "iowa_bb",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "fletcher_dd",
                        "count": 1,
                        "position": [6_000.0, 5_000.0, 0.0],
                    },
                ],
            },
        ],
    )
    sess_iowa = _build_session(prep_iowa, seed=4204)
    iowa = sess_iowa.context.units_by_side["blue"][0]
    _disable_equipment_by_name(iowa, "16-inch/50 Mk 7 Gun (3x3 turrets)")
    eng_iowa, ammo_iowa = _run_tactical_tick(sess_iowa)
    dec_iowa = _latest_decision(sess_iowa, iowa.entity_id)
    assert dec_iowa is not None
    assert dec_iowa.engagement_solution_valid is False
    assert dec_iowa.disposition is TargetingDisposition.NO_COMPATIBLE_FIRE_CONTROL
    assert dec_iowa.weapon_id == "5in38_naval"
    assert [e for e in eng_iowa if e.attacker_id == iowa.entity_id] == []
    assert [a for a in ammo_iowa if a.unit_id == iowa.entity_id] == []

    # 2. WW2 Shokaku: Type 89 12.7cm offline -> Type 96 25mm cannot steal Type 94 HA director.
    prep_shokaku = _prepare_scenario(
        name="WW2 Shokaku Type 94 HA director vs Type 96 25mm",
        era="ww2",
        date="1942-05-08T12:00:00Z",
        terrain_type="open_ocean",
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "shokaku_cv",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "p51d",
                        "count": 1,
                        "position": [4_000.0, 5_000.0, 1_500.0],
                    },
                ],
            },
        ],
    )
    sess_shokaku = _build_session(prep_shokaku, seed=4205)
    shokaku = sess_shokaku.context.units_by_side["blue"][0]
    p51 = sess_shokaku.context.units_by_side["red"][0]
    p51.position = Position(4_000.0, 5_000.0, 1_500.0)
    p51.air_posture = AirPosture.ON_STATION
    p51.flight_state = FlightState.AIRBORNE
    _disable_equipment_by_name(shokaku, "Type 89 12.7cm AA Gun (8x2)")
    eng_shokaku, ammo_shokaku = _run_tactical_tick(sess_shokaku)
    dec_shokaku = _latest_decision(sess_shokaku, shokaku.entity_id)
    assert dec_shokaku is not None
    assert dec_shokaku.engagement_solution_valid is False
    assert dec_shokaku.disposition is TargetingDisposition.NO_COMPATIBLE_FIRE_CONTROL
    assert dec_shokaku.weapon_id == "type96_25mm"
    assert [e for e in eng_shokaku if e.attacker_id == shokaku.entity_id] == []
    assert [a for a in ammo_shokaku if a.unit_id == shokaku.entity_id] == []


def test_post_movement_revalidation_rejects_disabled_authored_director() -> None:
    """_revalidate_tactical_engagement rejects offline or cross-bound directors."""
    prepared = _prepare_scenario(
        name="Modern M2A3 Bradley revalidation with disabled or cross-bound director",
        era="modern",
        date="2003-04-05T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_m2a3_bradley",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "us_m1a2_sep",
                        "count": 1,
                        "position": [2_000.0, 7_500.0, 0.0],
                    },
                ],
            },
        ],
    )
    session = _build_session(prepared, seed=4206)
    ctx = session.context
    bradley = ctx.units_by_side["blue"][0]
    target = ctx.units_by_side["red"][0]

    # Disable M242 so tick 1 establishes a valid TOW-2 + IBAS targeting decision.
    _disable_equipment_by_name(bradley, "M242 25mm Chain Gun")
    _run_tactical_tick(session)
    decision = _latest_decision(session, bradley.entity_id)
    assert decision is not None
    assert decision.engagement_solution_valid is True
    assert decision.weapon_id == "tow2_atgm"
    assert target.status is UnitStatus.ACTIVE

    manager = BattleManager(ctx.event_bus)
    # 1. Cross-binding check: both IBAS (3) and CIV (4) operational, but decision claims CIV (4)
    # as fire-control sensor for TOW-2 (mount atgm_tow2_launcher) -> rejected fail-closed!
    forged_civ_fc = dc_replace(
        decision,
        fire_control_sensor_source_equipment_index=4,
    )
    cross_disposition, cross_weapon = manager._revalidate_tactical_engagement(
        ctx,
        bradley,
        target,
        forged_civ_fc,
        current_distance_m=2_500.0,
    )
    assert cross_disposition is TargetingDisposition.NO_COMPATIBLE_FIRE_CONTROL
    assert cross_weapon is not None and cross_weapon.mount_id == "atgm_tow2_launcher"

    # 2. Offline authored director: keep contact on CIV (4) while disabling IBAS (3) ->
    # _revalidate_tactical_engagement reaches the fire-control gate and rejects offline IBAS!
    civ_contact_ibas_fc = dc_replace(
        decision,
        contact_sensor_source_equipment_index=4,
        sensing_sensor_source_equipment_index=4,
        fire_control_sensor_source_equipment_index=3,
    )
    _disable_equipment_by_name(bradley, "IBAS Thermal Sight")
    offline_disposition, offline_weapon = manager._revalidate_tactical_engagement(
        ctx,
        bradley,
        target,
        civ_contact_ibas_fc,
        current_distance_m=2_500.0,
    )
    assert offline_disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert offline_weapon is not None and offline_weapon.mount_id == "atgm_tow2_launcher"


def test_aggregation_roundtrip_preserves_mount_director_topology_and_isolation() -> None:
    """Aggregation/disaggregation round-trip preserves exact authored mount/director topology."""
    agg_cfg = AggregationConfig(
        enable_aggregation=True,
        aggregation_distance_m=50_000.0,
        disaggregate_distance_m=20_000.0,
        min_units_to_aggregate=2,
    )
    prepared = _prepare_scenario(
        name="Aggregation Mount-Director Topology",
        era="modern",
        date="2003-04-05T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,
        width_m=40_000.0,
        height_m=20_000.0,
        strategic_s=10.0,
        operational_s=10.0,
        tactical_s=5.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_m2a3_bradley",
                        "count": 2,
                        "position": [4_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 2,
                        "position": [4_000.0, 7_500.0, 0.0],
                    },
                ],
            },
        ],
    )
    session = _build_session(
        prepared,
        seed=4207,
        agg_config=agg_cfg,
        engagement_detection_range_m=5_000.0,
    )
    ctx = session.context
    initial_bradleys = list(ctx.units_by_side["blue"])
    initial_ids = [u.entity_id for u in initial_bradleys]
    assert len(initial_bradleys) == 2

    def _director_signature(entity_id: str) -> dict[str, tuple[tuple[str, ...], tuple[int, ...]]]:
        return {
            s.director_id: (s.directed_mount_ids, s.directed_weapon_source_indexes)
            for s in ctx.unit_sensor_attachments[entity_id]
            if s.director_id is not None
        }

    expected_signature = _director_signature(initial_ids[0])
    assert expected_signature == {
        "ibas_gunner_sight": (("atgm_tow2_launcher", "main_autocannon_25mm"), (0, 1)),
        "civ_commander_sight": (("main_autocannon_25mm",), (0,)),
    }
    expected_mounts = tuple(
        (w.source_equipment_index, w.mount_id)
        for w in ctx.unit_weapons[initial_ids[0]]
    )

    rng_before = copy.deepcopy(ctx.rng_manager.get_state())
    agg = ctx.aggregation_engine.aggregate(initial_ids, ctx)
    assert agg is not None
    assert ctx.aggregation_engine.disaggregate(agg.aggregate_id, ctx) == initial_ids
    assert ctx.rng_manager.get_state() == rng_before

    for uid in initial_ids:
        assert _director_signature(uid) == expected_signature
        assert tuple(
            (w.source_equipment_index, w.mount_id) for w in ctx.unit_weapons[uid]
        ) == expected_mounts

    disagg_bradley = ctx.units_by_side["blue"][0]
    _disable_equipment_by_name(disagg_bradley, "IBAS Thermal Sight")
    _disable_equipment_by_name(disagg_bradley, "M242 25mm Chain Gun")
    eng_after, ammo_after = _run_tactical_tick(session)
    dec = _latest_decision(session, disagg_bradley.entity_id)
    assert dec is not None
    assert dec.engagement_solution_valid is False
    assert dec.disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert dec.weapon_id == "tow2_atgm"
    assert [e for e in eng_after if e.attacker_id == disagg_bradley.entity_id] == []
    assert [a for a in ammo_after if a.unit_id == disagg_bradley.entity_id] == []


def test_scheduled_reinforcement_resolves_mount_director_topology_and_enforces_isolation() -> None:
    """Scheduled reinforcement resolves exact authored topology and blocks cross-director firing."""
    prepared = _prepare_scenario(
        name="Scheduled Reinforcement Mount-Director Topology",
        era="modern",
        date="2003-04-05T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,
        width_m=40_000.0,
        height_m=20_000.0,
        strategic_s=10.0,
        operational_s=10.0,
        tactical_s=5.0,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_m2a3_bradley",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 2,
                        "position": [20_000.0, 7_500.0, 0.0],
                    },
                ],
            },
        ],
        reinforcements=[
            {
                "side": "blue",
                "arrival_time_s": 0.0,
                "units": [
                    {"unit_type": "us_m2a3_bradley", "count": 1},
                ],
                "position": [20_000.0, 5_000.0, 0.0],
            },
        ],
    )
    session = _build_session(
        prepared,
        seed=4209,
        engagement_detection_range_m=5_000.0,
    )
    ctx = session.context
    initial_id = ctx.units_by_side["blue"][0].entity_id
    assert len(ctx.units_by_side["blue"]) == 1

    # Step 1 spawns the reinforcement at t=0 and triggers battle formation in sector 2.
    session.engine.step()
    assert len(ctx.units_by_side["blue"]) == 2
    reinf = next(u for u in ctx.units_by_side["blue"] if u.entity_id != initial_id)

    expected_dirs = {
        s.director_id: (s.directed_mount_ids, s.directed_weapon_source_indexes)
        for s in ctx.unit_sensor_attachments[initial_id]
        if s.director_id is not None
    }
    reinf_dirs = {
        s.director_id: (s.directed_mount_ids, s.directed_weapon_source_indexes)
        for s in ctx.unit_sensor_attachments[reinf.entity_id]
        if s.director_id is not None
    }
    assert reinf_dirs == expected_dirs
    assert tuple(
        (w.source_equipment_index, w.mount_id) for w in ctx.unit_weapons[reinf.entity_id]
    ) == tuple(
        (w.source_equipment_index, w.mount_id) for w in ctx.unit_weapons[initial_id]
    )

    # Disable IBAS + M242 on the newly arrived reinforcement: TOW-2 must NOT steal CIV.
    _disable_equipment_by_name(reinf, "IBAS Thermal Sight")
    _disable_equipment_by_name(reinf, "M242 25mm Chain Gun")
    eng_after, ammo_after = _run_tactical_tick(session)
    dec = _latest_decision(session, reinf.entity_id)
    assert dec is not None
    assert dec.engagement_solution_valid is False
    assert dec.disposition is TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE
    assert dec.weapon_id == "tow2_atgm"
    assert [e for e in eng_after if e.attacker_id == reinf.entity_id] == []
    assert [a for a in ammo_after if a.unit_id == reinf.entity_id] == []


def test_mount_director_provenance_fow_exposure_and_deterministic_replay() -> None:
    """Provenance exposes mount/director topology, FOW leaks nothing, replay is deterministic."""
    prepared = _prepare_scenario(
        name="Provenance FOW exposure and determinism",
        era="modern",
        date="2003-04-05T02:00:00Z",
        terrain_type="flat_desert",
        visibility_m=400.0,
        fog_of_war=True,
        sides=[
            {
                "side": "blue",
                "units": [
                    {
                        "unit_type": "us_m2a3_bradley",
                        "count": 1,
                        "position": [2_000.0, 5_000.0, 0.0],
                    },
                ],
            },
            {
                "side": "red",
                "units": [
                    {
                        "unit_type": "t72m",
                        "count": 2,
                        "position": [2_000.0, 7_500.0, 0.0],
                    },
                ],
            },
        ],
    )

    session_a = _build_session(prepared, seed=4208)
    session_b = _build_session(prepared, seed=4208)
    for session in (session_a, session_b):
        _disable_equipment_by_name(
            session.context.units_by_side["blue"][0],
            "IBAS Thermal Sight",
        )

    events_a: list[tuple[str, str, str]] = []
    events_b: list[tuple[str, str, str]] = []
    session_a.context.event_bus.subscribe(
        EngagementEvent,
        lambda e: events_a.append((e.attacker_id, e.target_id, e.weapon_id)),
    )
    session_b.context.event_bus.subscribe(
        EngagementEvent,
        lambda e: events_b.append((e.attacker_id, e.target_id, e.weapon_id)),
    )

    for _ in range(3):
        session_a.engine.step()
        session_b.engine.step()

    # Deterministic replay: byte-identical checkpoints and identical engagement sequences.
    ckpt_a = session_a.engine.checkpoint()
    ckpt_b = session_b.engine.checkpoint()
    assert ckpt_a == ckpt_b
    assert events_a == events_b

    # Provenance exposure on SimulationContext.get_state().
    state_a = session_a.context.get_state()
    bradley_id = session_a.context.units_by_side["blue"][0].entity_id
    bradley_topology = state_a["loadout_topology"][bradley_id]
    assert bradley_topology[0]["mount_id"] == "main_autocannon_25mm"
    assert bradley_topology[1]["mount_id"] == "atgm_tow2_launcher"
    assert bradley_topology[2]["mount_id"] == "coax_mg_762mm"
    assert bradley_topology[3]["director_id"] == "ibas_gunner_sight"
    assert bradley_topology[3]["directed_mount_ids"] == [
        "atgm_tow2_launcher",
        "main_autocannon_25mm",
    ]
    assert bradley_topology[3]["directed_weapon_source_indexes"] == [0, 1]
    assert bradley_topology[4]["director_id"] == "civ_commander_sight"
    assert bradley_topology[4]["directed_mount_ids"] == ["main_autocannon_25mm"]
    assert bradley_topology[4]["directed_weapon_source_indexes"] == [0]
    assert state_a["loadout_builder_fingerprint"] == session_b.context.get_state()["loadout_builder_fingerprint"]
    assert len(state_a["loadout_builder_fingerprint"]) == 64

    # Exposure boundary: PRIVILEGED_ENGINE exposes Bradley's decision while red's SIDE_FOW
    # view contains only red's own decisions and leaks zero Blue unit/director internals.
    bundle = capture_targeting_exposure(
        engine_tick=session_a.context.clock.tick_count,
        runtime=session_a.context.tactical_targeting,
        fog_of_war=session_a.context.fog_of_war,
        fog_of_war_enabled=True,
        viewer_sides=sorted(session_a.context.units_by_side),
    )
    assert bundle.side_fow_available is True
    assert any(d.shooter_id == bradley_id for d in bundle.privileged.decisions)
    red_exposure = next(side for side in bundle.sides if side.viewer_side == "red")
    assert red_exposure.viewer_side == "red"
    assert all(d.shooter_id != bradley_id for d in red_exposure.decisions)
    assert all(d.shooter_id.startswith("red_") for d in red_exposure.decisions)
    red_wire = red_exposure.to_wire()
    assert red_wire["scope"] == TargetingExposureScope.SIDE_FOW.value
    assert bradley_id not in str(red_wire)

    # Every LOCAL_FIRE_CONTROL sensor on active units resolves to an explicit director_id.
    for unit in session_a.context.all_units():
        for sensor in session_a.context.unit_sensor_attachments[unit.entity_id]:
            if sensor_targeting_class(sensor.modeled_role) is SensorTargetingClass.LOCAL_FIRE_CONTROL:
                assert sensor.director_id is not None
