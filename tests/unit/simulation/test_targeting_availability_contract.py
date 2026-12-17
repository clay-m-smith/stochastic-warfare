"""Unit tests for Phase 130 (REM-043) availability-aware targeting contracts."""

from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from stochastic_warfare.core.events import EventBus
from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.detection.fog_of_war import SideWorldView
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.simulation.battle import BattleManager, _EngagementIntent
from stochastic_warfare.simulation.loadouts import (
    SensorModeledRole,
    WeaponModeledRole,
)
from stochastic_warfare.simulation.tactical_targeting import (
    ContactSource,
    EffectiveRangeBasis,
    FireControlSource,
    TacticalSelectionProvenance,
    TacticalTargetingDecision,
    TacticalTargetingPicture,
    TacticalTargetingRuntime,
    TargetSelectionPolicyMode,
    TargetingAvailabilityTier,
    TargetingDisposition,
    ThreatScoreBasis,
    targeting_availability_tier,
    targeting_availability_tier_rank,
    targeting_disposition_is_permanently_unsupported,
    targeting_disposition_is_temporarily_unavailable,
    targeting_disposition_is_valid_engagement,
    targeting_selection_provenance_from_state,
    targeting_selection_provenance_to_state,
)
from stochastic_warfare.simulation.targeting_exposure import (
    TargetingExposureScope,
    capture_targeting_exposure,
    decode_stored_targeting_exposure,
)


def _serviceable_decision(
    *,
    fog_of_war_enabled: bool = False,
    shooter_id: str = "blue-1",
    shooter_side: str = "blue",
    target_id: str = "red-1",
    target_side: str = "red",
    ordinal: int = 0,
    disposition: TargetingDisposition = TargetingDisposition.VALID_STANDOFF_HOLD,
) -> TacticalTargetingDecision:
    valid = targeting_disposition_is_valid_engagement(disposition)
    is_hold = disposition is TargetingDisposition.VALID_STANDOFF_HOLD
    return TacticalTargetingDecision(
        engine_tick=7,
        logical_time_s=30.0,
        battle_id="battle-alpha",
        ordinal=ordinal,
        shooter_id=shooter_id,
        shooter_side=shooter_side,
        shooter_domain=Domain.GROUND,
        target_id=target_id,
        target_side=target_side,
        target_domain=Domain.GROUND,
        distance_m=500.0,
        weapon_id="direct-gun",
        weapon_source_equipment_index=0,
        weapon_modeled_role=WeaponModeledRole.GROUND_DIRECT_FIRE,
        ammunition_id="direct-shell",
        physical_max_range_m=1_000.0,
        predictive_effective_range_m=800.0,
        effective_range_basis=EffectiveRangeBasis.AUTHORED,
        legacy_derived_reference_range_m=800.0,
        contact_source=(
            ContactSource.FOW_OBSERVER_WITNESS
            if fog_of_war_enabled
            else ContactSource.NON_FOW_LOCAL_OBSERVATION
        ),
        observing_unit_id=shooter_id,
        contact_sensor_source_equipment_index=1 if fog_of_war_enabled else None,
        contact_sensor_id="binoculars_ww1" if fog_of_war_enabled else None,
        contact_sensor_modeled_role=(
            SensorModeledRole.VISUAL_OBSERVATION if fog_of_war_enabled else None
        ),
        contact_time_s=30.0,
        contact_range_m=500.0 if fog_of_war_enabled else 1_000.0,
        visibility_bound_m=1_000.0,
        sensing_sensor_source_equipment_index=1 if fog_of_war_enabled else None,
        sensing_sensor_id="binoculars_ww1" if fog_of_war_enabled else None,
        sensing_sensor_modeled_role=(
            SensorModeledRole.VISUAL_OBSERVATION if fog_of_war_enabled else None
        ),
        sensing_range_m=500.0 if fog_of_war_enabled else 1_000.0,
        fire_control_source=FireControlSource.DIRECT_VISUAL,
        fire_control_sensor_source_equipment_index=None,
        fire_control_sensor_id=None,
        fire_control_sensor_modeled_role=None,
        fire_control_range_m=1_000.0,
        disposition=disposition,
        authorized_standoff_m=500.0 if is_hold else 0.0,
        hold_authorized=is_hold,
        engagement_solution_valid=valid,
        sensing_aware_standoff_enabled=True,
        fog_of_war_enabled=fog_of_war_enabled,
        consumable=True,
    )


def _serviceable_provenance(
    decision: TacticalTargetingDecision,
    *,
    selection_mode: TargetSelectionPolicyMode = TargetSelectionPolicyMode.THREAT_SCORED,
) -> TacticalSelectionProvenance:
    tier = targeting_availability_tier(decision.disposition)
    if tier is TargetingAvailabilityTier.NO_SOLUTION:
        return TacticalSelectionProvenance(
            engine_tick=decision.engine_tick,
            logical_time_s=decision.logical_time_s,
            battle_id=decision.battle_id,
            ordinal=decision.ordinal,
            shooter_id=decision.shooter_id,
            shooter_side=decision.shooter_side,
            selected_target_id=None,
            selection_mode=selection_mode,
            availability_tier=tier,
            disposition=decision.disposition,
            threat_score_basis=ThreatScoreBasis.NONE,
            threat_component=0.0,
            pk_component=0.0,
            value_component=0.0,
            distance_penalty=0.0,
            weapon_range_m=0.0,
            composite_score=0.0,
            evaluated_candidate_count=0,
            serviceable_candidate_count=0,
            temporarily_unavailable_candidate_count=0,
            permanently_unsupported_candidate_count=0,
            fog_of_war_enabled=decision.fog_of_war_enabled,
            consumable=decision.consumable,
        )
    basis = (
        ThreatScoreBasis.FOW_CONTACT_DETECTED
        if decision.fog_of_war_enabled
        else ThreatScoreBasis.FULL_INFORMATION
    )
    if tier is TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED:
        return TacticalSelectionProvenance(
            engine_tick=decision.engine_tick,
            logical_time_s=decision.logical_time_s,
            battle_id=decision.battle_id,
            ordinal=decision.ordinal,
            shooter_id=decision.shooter_id,
            shooter_side=decision.shooter_side,
            selected_target_id=decision.target_id,
            selection_mode=selection_mode,
            availability_tier=tier,
            disposition=decision.disposition,
            threat_score_basis=basis,
            threat_component=1.0,
            pk_component=0.0,
            value_component=1.0,
            distance_penalty=1.0,
            weapon_range_m=0.0,
            composite_score=0.0,
            evaluated_candidate_count=1,
            serviceable_candidate_count=0,
            temporarily_unavailable_candidate_count=0,
            permanently_unsupported_candidate_count=1,
            fog_of_war_enabled=decision.fog_of_war_enabled,
            consumable=decision.consumable,
        )
    weapon_range_m = decision.physical_max_range_m
    pk = min(3.0, weapon_range_m / max(1.0, decision.distance_m))
    dist_pen = max(1.0, decision.distance_m / max(1.0, weapon_range_m))
    threat = 1.0
    value = 1.3
    return TacticalSelectionProvenance(
        engine_tick=decision.engine_tick,
        logical_time_s=decision.logical_time_s,
        battle_id=decision.battle_id,
        ordinal=decision.ordinal,
        shooter_id=decision.shooter_id,
        shooter_side=decision.shooter_side,
        selected_target_id=decision.target_id,
        selection_mode=selection_mode,
        availability_tier=tier,
        disposition=decision.disposition,
        threat_score_basis=basis,
        threat_component=threat,
        pk_component=pk,
        value_component=value,
        distance_penalty=dist_pen,
        weapon_range_m=weapon_range_m,
        composite_score=(threat * pk * value) / dist_pen,
        evaluated_candidate_count=2,
        serviceable_candidate_count=1 if tier is TargetingAvailabilityTier.SERVICEABLE else 0,
        temporarily_unavailable_candidate_count=(
            1 if tier is TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE else 1
        ),
        permanently_unsupported_candidate_count=(
            0 if tier is TargetingAvailabilityTier.SERVICEABLE else 1
        ),
        fog_of_war_enabled=decision.fog_of_war_enabled,
        consumable=decision.consumable,
    )


def _no_target_decision(
    *,
    shooter_id: str = "red-1",
    shooter_side: str = "red",
    ordinal: int = 1,
    fog_of_war_enabled: bool = False,
) -> TacticalTargetingDecision:
    return TacticalTargetingDecision(
        engine_tick=7,
        logical_time_s=30.0,
        battle_id="battle-alpha",
        ordinal=ordinal,
        shooter_id=shooter_id,
        shooter_side=shooter_side,
        shooter_domain=Domain.GROUND,
        target_id=None,
        target_side=None,
        target_domain=None,
        distance_m=0.0,
        weapon_id=None,
        weapon_source_equipment_index=None,
        weapon_modeled_role=None,
        ammunition_id=None,
        physical_max_range_m=0.0,
        predictive_effective_range_m=0.0,
        effective_range_basis=None,
        legacy_derived_reference_range_m=0.0,
        contact_source=ContactSource.NONE,
        observing_unit_id=None,
        contact_sensor_source_equipment_index=None,
        contact_sensor_id=None,
        contact_sensor_modeled_role=None,
        contact_time_s=None,
        contact_range_m=0.0,
        visibility_bound_m=1_000.0,
        sensing_sensor_source_equipment_index=None,
        sensing_sensor_id=None,
        sensing_sensor_modeled_role=None,
        sensing_range_m=0.0,
        fire_control_source=FireControlSource.NONE,
        fire_control_sensor_source_equipment_index=None,
        fire_control_sensor_id=None,
        fire_control_sensor_modeled_role=None,
        fire_control_range_m=0.0,
        disposition=TargetingDisposition.NO_TARGET,
        authorized_standoff_m=0.0,
        hold_authorized=False,
        engagement_solution_valid=False,
        sensing_aware_standoff_enabled=True,
        fog_of_war_enabled=fog_of_war_enabled,
        consumable=True,
    )


def test_disposition_availability_tier_partition_is_exact_and_monotonic() -> None:
    """Every TargetingDisposition belongs to exactly one tier with strict rank order."""
    seen: dict[TargetingAvailabilityTier, list[TargetingDisposition]] = {
        tier: [] for tier in TargetingAvailabilityTier
    }
    for disposition in TargetingDisposition:
        tier = targeting_availability_tier(disposition)
        seen[tier].append(disposition)
        flags = (
            targeting_disposition_is_valid_engagement(disposition),
            targeting_disposition_is_temporarily_unavailable(disposition),
            targeting_disposition_is_permanently_unsupported(disposition),
        )
        if tier is TargetingAvailabilityTier.NO_SOLUTION:
            assert flags == (False, False, False)
        else:
            assert sum(flags) == 1

    assert sum(len(items) for items in seen.values()) == len(TargetingDisposition)
    assert TargetingDisposition.WEAPON_ON_COOLDOWN in seen[
        TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE
    ]
    assert TargetingDisposition.NO_FIREABLE_AMMUNITION in seen[
        TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED
    ]
    assert TargetingDisposition.FIRE_CONTROL_SENSOR_OFFLINE in seen[
        TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED
    ]
    assert TargetingDisposition.TARGET_DOMAIN_UNSUPPORTED in seen[
        TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED
    ]
    assert (
        targeting_availability_tier_rank(TargetingAvailabilityTier.SERVICEABLE)
        < targeting_availability_tier_rank(TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE)
        < targeting_availability_tier_rank(TargetingAvailabilityTier.PERMANENTLY_UNSUPPORTED)
        < targeting_availability_tier_rank(TargetingAvailabilityTier.NO_SOLUTION)
    )


def test_selection_provenance_round_trip_and_invariant_rejection() -> None:
    """TacticalSelectionProvenance round-trips losslessly and fails closed on tampering."""
    decision = _serviceable_decision(fog_of_war_enabled=False)
    provenance = _serviceable_provenance(decision)
    encoded = targeting_selection_provenance_to_state(provenance)
    assert targeting_selection_provenance_from_state(encoded) == provenance

    # 1. Availability tier disagrees with disposition
    with pytest.raises(ValueError, match="availability_tier disagrees with disposition"):
        replace(
            provenance,
            availability_tier=TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE,
        )

    # 2. TEMPORARILY_UNAVAILABLE selected while serviceable candidates exist
    cooldown_decision = _serviceable_decision(
        disposition=TargetingDisposition.WEAPON_ON_COOLDOWN,
    )
    cooldown_prov = _serviceable_provenance(cooldown_decision)
    with pytest.raises(ValueError, match="when serviceable candidates exist"):
        replace(
            cooldown_prov,
            evaluated_candidate_count=3,
            serviceable_candidate_count=1,
        )

    # 3. PERMANENTLY_UNSUPPORTED selected while temporarily unavailable candidates exist
    unsupported_decision = _serviceable_decision(
        disposition=TargetingDisposition.NO_FIREABLE_AMMUNITION,
    )
    unsupported_prov = _serviceable_provenance(unsupported_decision)
    with pytest.raises(ValueError, match="when higher-tier candidates exist"):
        replace(
            unsupported_prov,
            evaluated_candidate_count=2,
            temporarily_unavailable_candidate_count=1,
        )

    # 4. PERMANENTLY_UNSUPPORTED claiming non-zero composite score or weapon range
    with pytest.raises(ValueError, match="zero weapon_range_m"):
        replace(
            unsupported_prov,
            weapon_range_m=1_000.0,
            pk_component=2.0,
            composite_score=2.0,
        )

    # 5. FOW provenance claiming FULL_INFORMATION basis
    fow_decision = _serviceable_decision(fog_of_war_enabled=True)
    fow_prov = _serviceable_provenance(fow_decision)
    with pytest.raises(ValueError, match="FOW_CONTACT_\\*"):
        replace(fow_prov, threat_score_basis=ThreatScoreBasis.FULL_INFORMATION)

    # 6. Composite score formula tampering
    with pytest.raises(ValueError, match="composite_score disagrees"):
        replace(provenance, composite_score=provenance.composite_score + 0.5)

    # 7. Candidate count conservation tampering
    with pytest.raises(ValueError, match="do not sum"):
        replace(provenance, evaluated_candidate_count=99)

    # 8. Extra wire key rejected
    bad_wire = copy.deepcopy(encoded)
    bad_wire["extra_key"] = 1
    with pytest.raises(ValueError, match="invalid key topology"):
        targeting_selection_provenance_from_state(bad_wire)


def test_targeting_runtime_persists_and_atomically_validates_selection_provenance() -> None:
    """Picture and runtime persist 1-to-1 selection provenance and reject corruption atomically."""
    blue = _serviceable_decision(fog_of_war_enabled=False)
    red = _no_target_decision(fog_of_war_enabled=False)
    blue_prov = _serviceable_provenance(blue)
    red_prov = _serviceable_provenance(red)

    runtime = TacticalTargetingRuntime(
        sensing_aware_standoff_enabled=True,
        unit_sides={"blue-1": "blue", "red-1": "red"},
    )
    interval = runtime.stage_interval(
        engine_tick=7,
        logical_time_s=30.0,
        fog_of_war_enabled=False,
        unit_sides={"blue-1": "blue", "red-1": "red"},
        battle_memberships={"battle-alpha": ("blue-1", "red-1")},
    )
    picture = TacticalTargetingPicture(
        engine_tick=7,
        logical_time_s=30.0,
        battle_id="battle-alpha",
        fog_of_war_enabled=False,
        decisions=(blue, red),
        selection_provenances=(blue_prov, red_prov),
    )
    runtime.publish_interval(interval, (picture,))
    assert runtime.selection_provenance_for(
        engine_tick=7,
        battle_id="battle-alpha",
        shooter_id="blue-1",
    ) == blue_prov
    assert runtime.latest_selection_provenances() == (blue_prov, red_prov)

    saved = runtime.get_state()
    assert len(saved["latest_pictures"][0]["selection_provenances"]) == 2
    restored = TacticalTargetingRuntime(
        sensing_aware_standoff_enabled=True,
        unit_sides={"blue-1": "blue", "red-1": "red"},
    )
    restored.set_state(saved)
    assert restored.get_state() == saved
    assert restored.latest_selection_provenances() == (blue_prov, red_prov)

    # Atomic rejection on tampered provenance target_id
    tampered = copy.deepcopy(saved)
    tampered["latest_pictures"][0]["selection_provenances"][0]["selected_target_id"] = "red-999"
    with pytest.raises(ValueError, match="selected_target_id disagrees"):
        restored.set_state(tampered)
    assert restored.get_state() == saved

    # Atomic rejection on stripped provenance entry
    stripped = copy.deepcopy(saved)
    stripped["latest_pictures"][0]["selection_provenances"].pop()
    with pytest.raises(ValueError, match="must match every decision 1-to-1"):
        restored.set_state(stripped)
    assert restored.get_state() == saved


def test_privileged_exposure_carries_selection_provenance_without_side_fow_leak() -> None:
    """Privileged storage root persists selection provenance; SIDE_FOW never sees it."""
    blue = _serviceable_decision(fog_of_war_enabled=True)
    red = _no_target_decision(fog_of_war_enabled=True)
    blue_prov = _serviceable_provenance(blue)
    red_prov = _serviceable_provenance(red)

    runtime = TacticalTargetingRuntime(
        sensing_aware_standoff_enabled=True,
        unit_sides={"blue-1": "blue", "red-1": "red"},
    )
    interval = runtime.stage_interval(
        engine_tick=7,
        logical_time_s=30.0,
        fog_of_war_enabled=True,
        unit_sides={"blue-1": "blue", "red-1": "red"},
        battle_memberships={"battle-alpha": ("blue-1", "red-1")},
    )
    runtime.publish_interval(
        interval,
        (
            TacticalTargetingPicture(
                engine_tick=7,
                logical_time_s=30.0,
                battle_id="battle-alpha",
                fog_of_war_enabled=True,
                decisions=(blue, red),
                selection_provenances=(blue_prov, red_prov),
            ),
        ),
    )

    contact_track = SimpleNamespace(
        track_id="fow-track-0001",
        side="blue",
        state=SimpleNamespace(position=(500.0, 0.0), velocity=(0.0, 0.0)),
        position_uncertainty=5.0,
        status=SimpleNamespace(name="CONFIRMED"),
        covariance_provenance=None,
    )
    contact = SimpleNamespace(
        track=contact_track,
        contact_info=SimpleNamespace(
            level=SimpleNamespace(name="DETECTED"),
            domain_estimate=None,
            type_estimate=None,
            specific_estimate=None,
            confidence=0.4,
        ),
        first_detected_time=30.0,
        last_sensor_contact_time=30.0,
    )
    blue_view = SideWorldView(side="blue", contacts={"red-1": contact})
    red_view = SideWorldView(side="red", contacts={})
    fog = SimpleNamespace(
        peek_world_view=lambda side: blue_view if side == "blue" else red_view
    )

    bundle = capture_targeting_exposure(
        engine_tick=7,
        runtime=runtime,
        fog_of_war=fog,
        fog_of_war_enabled=True,
        viewer_sides=("blue", "red"),
    )
    assert bundle.privileged_selection_provenance == (blue_prov, red_prov)

    unit_frames = (
        {"id": "blue-1", "side": "blue"},
        {"id": "red-1", "side": "red"},
    )
    wire = bundle.to_wire(unit_frames=unit_frames, fog_of_war_enabled=True)
    wire["tick"] = 7
    wire["units"] = list(unit_frames)
    assert "privileged_selection_provenance" in wire
    assert len(wire["privileged_selection_provenance"]) == 2
    for side_payload in wire["side_fow"].values():
        assert "privileged_selection_provenance" not in side_payload
        serialized = str(side_payload)
        for forbidden in (
            "threat_component",
            "pk_component",
            "value_component",
            "composite_score",
            "threat_score_basis",
            "weapon_range_m",
            "evaluated_candidate_count",
        ):
            assert forbidden not in serialized

    decoded = decode_stored_targeting_exposure(engine_tick=7, stored_frame=wire)
    assert decoded.bundle.privileged_selection_provenance == (blue_prov, red_prov)
    assert decoded.for_side("blue").exposure.viewer_side == "blue"

    # Tamper: stripped provenance entry rejects fail-closed
    stripped = copy.deepcopy(wire)
    stripped["privileged_selection_provenance"].pop()
    with pytest.raises(ValueError, match="must match privileged decisions 1-to-1"):
        decode_stored_targeting_exposure(engine_tick=7, stored_frame=stripped)

    # Tamper: injected provenance inside SIDE_FOW rejects fail-closed
    leaked = copy.deepcopy(wire)
    leaked["side_fow"]["blue"]["privileged_selection_provenance"] = wire[
        "privileged_selection_provenance"
    ]
    with pytest.raises(ValueError, match="invalid key topology"):
        decode_stored_targeting_exposure(engine_tick=7, stored_frame=leaked)

    assert TargetingExposureScope.SIDE_FOW.value == "SIDE_FOW"


def test_score_target_zeroes_unsupported_domain_and_respects_fow_contact_levels() -> None:
    """No phantom 1,000 m fallback range; FOW scoring reads only ContactInfo."""
    bm = BattleManager(event_bus=EventBus())
    ground_wpn_def = SimpleNamespace(
        max_range_m=3_000.0,
        effective_target_domains=lambda: {"GROUND"},
    )
    ground_wpn = SimpleNamespace(
        weapon_id="gun_120",
        definition=ground_wpn_def,
        operational=True,
    )
    inop_wpn = SimpleNamespace(
        weapon_id="gun_broken",
        definition=ground_wpn_def,
        operational=False,
    )
    attacker = SimpleNamespace(
        entity_id="blue-1",
        side="blue",
        domain=Domain.GROUND,
        armor_front=100.0,
    )
    aerial_target = SimpleNamespace(
        entity_id="red-air",
        side="red",
        domain=Domain.AERIAL,
    )
    ctx_non_fow = SimpleNamespace(
        unit_weapons={"red-air": [(ground_wpn, [])]},
        cal_flat={"enable_fog_of_war": False},
    )
    # Unsupported target domain -> exact 0.0 (no phantom 1,000 m range!)
    assert bm._score_target(attacker, aerial_target, 1_500.0, [(ground_wpn, [])], ctx_non_fow) == 0.0
    # Inoperable weapon only -> exact 0.0
    ground_target = SimpleNamespace(
        entity_id="red-gnd",
        side="red",
        domain=Domain.GROUND,
        support_type=SimpleNamespace(name="HQ"),
    )
    assert bm._score_target(attacker, ground_target, 1_500.0, [(inop_wpn, [])], ctx_non_fow) == 0.0

    # FOW DETECTED contact: HQ ground truth and hidden weapons must NOT leak
    detected_contact = SimpleNamespace(
        contact_info=ContactInfo(
            level=ContactLevel.DETECTED,
            domain_estimate=None,
            type_estimate=None,
            specific_estimate=None,
            confidence=0.4,
        )
    )
    plain_target = SimpleNamespace(
        entity_id="red-plain",
        side="red",
        domain=Domain.GROUND,
    )
    view = SideWorldView(
        side="blue",
        contacts={"red-gnd": detected_contact, "red-plain": detected_contact},
    )
    ctx_fow = SimpleNamespace(
        unit_weapons={
            "red-gnd": [(SimpleNamespace(definition=SimpleNamespace(max_range_m=50_000.0, effective_target_domains=lambda: {"GROUND"})), [])],
            "red-plain": [],
        },
        cal_flat={"enable_fog_of_war": True},
        fog_of_war=SimpleNamespace(peek_world_view=lambda side: view),
    )
    b_hq = bm._compute_target_score_breakdown(
        attacker,
        ground_target,
        1_500.0,
        [(ground_wpn, [])],
        ctx_fow,
    )
    b_plain = bm._compute_target_score_breakdown(
        attacker,
        plain_target,
        1_500.0,
        [(ground_wpn, [])],
        ctx_fow,
    )
    assert b_hq.threat_score_basis is ThreatScoreBasis.FOW_CONTACT_DETECTED
    assert b_hq == b_plain

    # FOW IDENTIFIED armor vs infantry: scored strictly by ContactInfo, not unit_weapons
    id_armor = SimpleNamespace(
        contact_info=ContactInfo(
            level=ContactLevel.IDENTIFIED,
            domain_estimate="GROUND",
            type_estimate="t72m",
            specific_estimate="t72m",
            confidence=0.95,
        )
    )
    id_inf = SimpleNamespace(
        contact_info=ContactInfo(
            level=ContactLevel.IDENTIFIED,
            domain_estimate="GROUND",
            type_estimate="german_sturmtruppen",
            specific_estimate="german_sturmtruppen",
            confidence=0.95,
        )
    )
    view_id = SideWorldView(
        side="blue",
        contacts={"red-gnd": id_armor, "red-plain": id_inf},
    )
    ctx_fow_id = SimpleNamespace(
        unit_weapons={"red-gnd": [], "red-plain": [(ground_wpn, [])]},
        cal_flat={"enable_fog_of_war": True},
        fog_of_war=SimpleNamespace(peek_world_view=lambda side: view_id),
    )
    b_armor = bm._compute_target_score_breakdown(
        attacker,
        ground_target,
        1_500.0,
        [(ground_wpn, [])],
        ctx_fow_id,
    )
    b_inf = bm._compute_target_score_breakdown(
        attacker,
        plain_target,
        1_500.0,
        [(ground_wpn, [])],
        ctx_fow_id,
    )
    assert b_armor.threat_score_basis is ThreatScoreBasis.FOW_CONTACT_IDENTIFIED
    assert b_armor.composite_score > b_inf.composite_score


def test_arbitrate_engagement_intents_prioritizes_availability_tier_first() -> None:
    """Serviceable intent strictly defeats higher-scored unavailable intent."""
    att_a = SimpleNamespace(
        source_equipment_index=0,
        weapon=SimpleNamespace(weapon_id="w_a"),
    )
    att_b = SimpleNamespace(
        source_equipment_index=1,
        weapon=SimpleNamespace(weapon_id="w_b"),
    )
    high_unavailable = _EngagementIntent(
        target=SimpleNamespace(entity_id="red-hq", side="red", position=Position(0, 0, 0)),
        attachment=att_a,
        ammunition=SimpleNamespace(ammo_id="a1"),
        distance_m=200.0,
        target_score=99.0,
        weapon_fit_score=3.0,
        availability_tier=TargetingAvailabilityTier.TEMPORARILY_UNAVAILABLE,
    )
    low_serviceable = _EngagementIntent(
        target=SimpleNamespace(entity_id="red-inf", side="red", position=Position(0, 0, 0)),
        attachment=att_b,
        ammunition=SimpleNamespace(ammo_id="a2"),
        distance_m=1_000.0,
        target_score=0.5,
        weapon_fit_score=1.0,
        availability_tier=TargetingAvailabilityTier.SERVICEABLE,
    )
    for mode in ("threat_scored", "closest", "nearest"):
        winner = BattleManager._arbitrate_engagement_intents(
            (high_unavailable, low_serviceable),
            target_selection_mode=mode,
        )
        assert winner is low_serviceable


@pytest.mark.test_evidence("structural_only")
def test_spec_disposition_partition_matches_code_exactly() -> None:
    """Phase 130 spec enumerates the exact 36 TargetingDisposition members per tier."""
    from pathlib import Path
    import re

    spec_path = (
        Path(__file__).resolve().parents[3]
        / "docs"
        / "specs"
        / "sensing-aware-tactical-standoff.md"
    )
    text = spec_path.read_text(encoding="utf-8")
    section_start = text.index("### Exact availability hierarchy and disposition partition")
    section_end = text.index("### Selection, fire-control, and cooldown semantics", section_start)
    section = text[section_start:section_end]
    tier_blocks = re.findall(
        r"\d+\.\s+\*\*`([A-Z_]+)`\*\*.*?\(([^)]+)\)\.",
        section,
        flags=re.DOTALL,
    )
    assert len(tier_blocks) == 4
    seen: set[TargetingDisposition] = set()
    for tier_name, members_blob in tier_blocks:
        tier = TargetingAvailabilityTier(tier_name)
        names = re.findall(r"`([A-Z0-9_]+)`", members_blob)
        assert len(names) == len(set(names))
        expected = {
            disp
            for disp in TargetingDisposition
            if targeting_availability_tier(disp) is tier
        }
        actual = {TargetingDisposition[name] for name in names}
        assert actual == expected
        seen |= actual
    assert seen == set(TargetingDisposition)
