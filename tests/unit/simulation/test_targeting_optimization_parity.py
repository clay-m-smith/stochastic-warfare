"""Behavioral parity and edge-case tests for Wave A Slice 1 targeting and clustering optimizations."""

from __future__ import annotations

import math
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.detection.estimation import Track, TrackState, TrackStatus
from stochastic_warfare.detection.fog_of_war import (
    ContactRecord,
    ObserverDetectionWitness,
    SideWorldView,
)
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.detection.sensors import SensorDefinition, SensorInstance, SensorType
from stochastic_warfare.entities.base import Unit, UnitStatus
from stochastic_warfare.entities.equipment import EquipmentCategory, EquipmentItem
from stochastic_warfare.simulation.battle import (
    BattleConfig,
    BattleContext,
    BattleManager,
    _TargetingIntervalEvidenceCache,
    _TargetingObservationSnapshot,
)
from stochastic_warfare.simulation.engine import EngineConfig
from stochastic_warfare.simulation.loadout_contracts import (
    EquipmentMappingError,
    ReferenceKind,
    SensorModeledRole,
    WeaponModeledRole,
    allowed_shooter_domains_for_sensor_role,
    compatible_sensor_roles_for_weapon_role,
    required_domains_for_sensor_role,
    required_domains_for_weapon_role,
    sensor_targeting_class,
    weapon_role_supports_target_domain,
    weapon_standoff_class,
)
from stochastic_warfare.simulation.loadouts import SensorAttachment
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.tactical_targeting import (
    ContactSource,
    FireControlSource,
    TacticalSelectionProvenance,
    TacticalTargetingDecision,
    TacticalTargetingPicture,
    TargetSelectionPolicyMode,
    TargetingAvailabilityTier,
    TargetingDisposition,
    ThreatScoreBasis,
    _require_non_negative_number,
    saturating_range_product,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = REPO_ROOT / "data"


def _make_unit(
    entity_id: str,
    side: str,
    easting: float,
    northing: float,
    *,
    domain: Domain = Domain.GROUND,
    altitude: float = 0.0,
    parent_id: str | None = None,
) -> Unit:
    unit = Unit(
        entity_id=entity_id,
        name=entity_id,
        side=side,
        domain=domain,
        position=Position(easting=easting, northing=northing, altitude=altitude),
    )
    unit.status = UnitStatus.ACTIVE
    if parent_id is not None:
        unit.parent_id = parent_id
    return unit


def _make_fused_contact(
    target_id: str,
    *,
    level: ContactLevel = ContactLevel.DETECTED,
    status: TrackStatus = TrackStatus.CONFIRMED,
    logical_time_s: float = 5.0,
) -> ContactRecord:
    contact_info = ContactInfo(
        level=level,
        domain_estimate="GROUND",
        type_estimate=None,
        specific_estimate=None,
        confidence=0.9,
    )
    track = Track(
        track_id=f"trk-{target_id}",
        side="blue",
        contact_info=contact_info,
        state=TrackState(
            position=np.array([100.0, 0.0], dtype=np.float64),
            velocity=np.array([0.0, 0.0], dtype=np.float64),
            covariance=np.eye(4, dtype=np.float64) * 25.0,
            last_update_time=logical_time_s,
        ),
        status=status,
    )
    return ContactRecord(
        contact_id=target_id,
        track=track,
        contact_info=contact_info,
        first_detected_time=logical_time_s,
        last_sensor_contact_time=logical_time_s,
        reporting_sensors=["optical_sight"],
    )


class TestScalarAndEnumFastPaths:
    """Verify scalar range validation and enum lookups preserve exact fail-closed contracts."""

    def test_saturating_range_product_valid_and_saturation_cases(self) -> None:
        max_val = sys.float_info.max
        assert saturating_range_product() == 1.0
        assert saturating_range_product(500.0, 0.8, 1) == pytest.approx(400.0)
        assert saturating_range_product(np.float64(250.0), 0.5) == pytest.approx(125.0)
        assert saturating_range_product(0.0, 1e300) == 0.0
        assert saturating_range_product(-0.0, 10.0) == 0.0
        assert saturating_range_product(1e200, 1e200) == max_val
        assert saturating_range_product(max_val, 1.0) == max_val
        assert saturating_range_product(max_val, 0.5) == max_val * 0.5
        assert saturating_range_product(max_val, 2.0) == max_val
        # Preserve exact early-return semantics on zero and overflow saturation
        assert saturating_range_product(0.0, -1.0) == 0.0
        assert saturating_range_product(1e200, 1e200, -1.0) == max_val
        # Preserve exact underflow early-return semantics
        assert saturating_range_product(1e-200, 1e-200, 2.0) == 0.0

    @pytest.mark.parametrize(
        "bad_value",
        [True, False, -0.1, -1, float("nan"), float("inf"), float("-inf"), "1.0", None, np.int64(1)],
    )
    def test_saturating_range_product_and_validator_reject_invalid_values(
        self,
        bad_value: object,
    ) -> None:
        with pytest.raises(ValueError, match="range product factor 1 must be finite and non-negative"):
            saturating_range_product(1.0, bad_value)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="test_field must be finite and non-negative"):
            _require_non_negative_number(bad_value, label="test_field")

    def test_loadout_contract_enum_fast_paths_match_and_reject_raw_strings(self) -> None:
        for role in WeaponModeledRole:
            domains = required_domains_for_weapon_role(role)
            assert len(domains) >= 1
            for domain in Domain:
                supported = weapon_role_supports_target_domain(role, domain)
                assert isinstance(supported, bool)
                if domain in domains:
                    assert supported is True
            assert weapon_standoff_class(role) is not None
            assert isinstance(compatible_sensor_roles_for_weapon_role(role), tuple)

        for sensor_role in SensorModeledRole:
            assert len(required_domains_for_sensor_role(sensor_role)) >= 1
            assert sensor_targeting_class(sensor_role) is not None
            assert len(allowed_shooter_domains_for_sensor_role(sensor_role)) >= 1

        # Raw strings matching enum values must still be strictly rejected.
        with pytest.raises(EquipmentMappingError):
            required_domains_for_weapon_role("ground_direct_fire")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            weapon_role_supports_target_domain("ground_direct_fire", Domain.GROUND)  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            weapon_role_supports_target_domain(WeaponModeledRole.GROUND_DIRECT_FIRE, "GROUND")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            required_domains_for_sensor_role("ground_visual_sight")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            allowed_shooter_domains_for_sensor_role("ground_visual_sight")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            sensor_targeting_class("ground_visual_sight")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            weapon_standoff_class("ground_direct_fire")  # type: ignore[arg-type]
        with pytest.raises(EquipmentMappingError):
            compatible_sensor_roles_for_weapon_role("ground_direct_fire")  # type: ignore[arg-type]


class TestTargetingSnapshotAndFowPruningParity:
    """Verify observer-indexed FOW candidate pruning preserves exact decisions, provenance, and guards."""

    def test_observation_snapshot_indexes_live_witnesses_only_in_canonical_order(self) -> None:
        world_view = SideWorldView(
            side="blue",
            contacts={
                "red-b": _make_fused_contact("red-b", level=ContactLevel.DETECTED, status=TrackStatus.CONFIRMED),
                "red-a": _make_fused_contact("red-a", level=ContactLevel.IDENTIFIED, status=TrackStatus.CONFIRMED),
                "red-stale": _make_fused_contact("red-stale", level=ContactLevel.DETECTED, status=TrackStatus.STALE),
                "red-lost": _make_fused_contact("red-lost", level=ContactLevel.DETECTED, status=TrackStatus.LOST),
                "red-none": _make_fused_contact("red-none", level=ContactLevel.UNKNOWN, status=TrackStatus.CONFIRMED),
            },
            last_update_time=5.0,
        )
        witnesses = (
            ObserverDetectionWitness(
                side="blue",
                observer_unit_id="blue-1",
                target_id="red-b",
                source_equipment_index=0,
                sensor_id="optical_sight",
                modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT.value,
                logical_time_s=5.0,
                detected=True,
                probability=0.9,
                snr_db=10.0,
                range_m=500.0,
                sensor_type=SensorType.VISUAL.name,
                bearing_deg=90.0,
            ),
            ObserverDetectionWitness(
                side="blue",
                observer_unit_id="blue-1",
                target_id="red-a",
                source_equipment_index=0,
                sensor_id="optical_sight",
                modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT.value,
                logical_time_s=5.0,
                detected=True,
                probability=0.9,
                snr_db=10.0,
                range_m=400.0,
                sensor_type=SensorType.VISUAL.name,
                bearing_deg=90.0,
            ),
            ObserverDetectionWitness(
                side="blue",
                observer_unit_id="blue-1",
                target_id="red-stale",
                source_equipment_index=0,
                sensor_id="optical_sight",
                modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT.value,
                logical_time_s=5.0,
                detected=True,
                probability=0.9,
                snr_db=10.0,
                range_m=600.0,
                sensor_type=SensorType.VISUAL.name,
                bearing_deg=90.0,
            ),
            ObserverDetectionWitness(
                side="blue",
                observer_unit_id="blue-1",
                target_id="red-missing",
                source_equipment_index=0,
                sensor_id="optical_sight",
                modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT.value,
                logical_time_s=5.0,
                detected=True,
                probability=0.9,
                snr_db=10.0,
                range_m=700.0,
                sensor_type=SensorType.VISUAL.name,
                bearing_deg=90.0,
            ),
        )
        snapshot = _TargetingObservationSnapshot(
            fog_of_war_enabled=True,
            concealment_scores={},
            world_views={"blue": world_view},
            witnesses={"blue": witnesses},
            observer_track_supports={"blue": ()},
            cadence_ordinal=0,
            support_process_noise_std_mps2=0.5,
            support_max_position_uncertainty_m=200.0,
        )
        assert snapshot.candidate_target_ids_by_observer[("blue", "blue-1")] == ("red-a", "red-b")
        assert ("blue", "blue-2") not in snapshot.candidate_target_ids_by_observer

    def test_fow_pruning_preserves_no_target_vs_no_contact_and_range_policy_guard(self) -> None:
        manager = BattleManager(BattleConfig())
        blue_1 = _make_unit("blue-1", "blue", 0.0, 0.0)
        red_1 = _make_unit("red-1", "red", 500.0, 0.0)
        world_view = SideWorldView(side="blue", contacts={}, last_update_time=5.0)
        snapshot = _TargetingObservationSnapshot(
            fog_of_war_enabled=True,
            concealment_scores={},
            world_views={"blue": world_view},
            witnesses={"blue": ()},
            observer_track_supports={"blue": ()},
            cadence_ordinal=0,
            support_process_noise_std_mps2=0.5,
            support_max_position_uncertainty_m=200.0,
        )
        cache = _TargetingIntervalEvidenceCache(observation=snapshot)
        ctx = SimpleNamespace(
            clock=SimpleNamespace(tick_count=1, elapsed=timedelta(seconds=5.0)),
            cal_flat={"enable_fog_of_war": True, "visibility_m": 4_000.0},
            unit_sensor_attachments={},
            unit_weapons={},
        )
        battle = BattleContext(
            battle_id="battle-1",
            start_tick=1,
            start_time=datetime(2025, 1, 1, tzinfo=UTC),
            involved_sides=["blue", "red"],
            unit_ids={"blue-1", "red-1"},
        )

        # Opposing target exists, 0 witnesses -> NO_CONTACT with zero provenance counts.
        decision, provenance = manager._resolve_targeting_decision(
            ctx=ctx,
            battle=battle,
            shooter=blue_1,
            ordinal=0,
            unit_index={"blue-1": blue_1, "red-1": red_1},
            member_ids=("blue-1", "red-1"),
            evidence_cache=cache,
        )
        assert decision.disposition is TargetingDisposition.NO_CONTACT
        assert decision.visibility_bound_m == 4_000.0
        assert provenance.evaluated_candidate_count == 0
        assert provenance.availability_tier is TargetingAvailabilityTier.NO_SOLUTION

        # No opposing targets in battle -> NO_TARGET (distinct from NO_CONTACT).
        decision_empty, provenance_empty = manager._resolve_targeting_decision(
            ctx=ctx,
            battle=battle,
            shooter=blue_1,
            ordinal=0,
            unit_index={"blue-1": blue_1},
            member_ids=("blue-1",),
            evidence_cache=cache,
        )
        assert decision_empty.disposition is TargetingDisposition.NO_TARGET
        assert provenance_empty.evaluated_candidate_count == 0

        # Invalid observer environmental range evidence still fails closed even with 0 witnesses.
        bad_blue = _make_unit("blue-bad", "blue", 0.0, 0.0, altitude=float("nan"))
        with pytest.raises(RuntimeError, match="Targeting observer has invalid environmental range evidence"):
            manager._resolve_targeting_decision(
                ctx=ctx,
                battle=battle,
                shooter=bad_blue,
                ordinal=0,
                unit_index={"blue-bad": bad_blue, "red-1": red_1},
                member_ids=("blue-bad", "red-1"),
                evidence_cache=_TargetingIntervalEvidenceCache(observation=snapshot),
            )

    def test_non_fow_fast_pre_cull_still_fails_closed_on_malformed_sensor_range(self) -> None:
        manager = BattleManager(BattleConfig())
        blue_1 = _make_unit("blue-1", "blue", 0.0, 0.0)
        red_1 = _make_unit("red-1", "red", 500.0, 0.0)
        sensor_def = SensorDefinition(
            sensor_id="bad_sight",
            display_name="Bad Sight",
            sensor_type="VISUAL",
            max_range_m=2_000.0,
            detection_threshold=0.5,
            fov_deg=360.0,
            target_domains=["GROUND"],
        )
        equipment = EquipmentItem(
            equipment_id="eq_bad_sight",
            name="Bad Sight",
            category=EquipmentCategory.SENSOR,
            condition=1.0,
            operational=True,
        )
        sensor = SensorInstance(definition=sensor_def, equipment=equipment)
        equipment.condition = float("inf")
        attachment = SensorAttachment(
            sensor=sensor,
            source_equipment=equipment,
            source_equipment_index=0,
            modeled_role=SensorModeledRole.GROUND_VISUAL_SIGHT,
            reference_kind=ReferenceKind.EXACT,
            mapping_rationale=None,
            mapping_source=None,
            compatible_weapon_roles=(),
            compatible_weapon_source_indexes=(),
        )
        ctx = SimpleNamespace(
            clock=SimpleNamespace(tick_count=1, elapsed=timedelta(seconds=5.0)),
            cal_flat={"enable_fog_of_war": False, "visibility_m": 100.0},
            unit_sensor_attachments={"blue-1": (attachment,)},
            unit_weapons={},
        )
        battle = BattleContext(
            battle_id="battle-nonfow",
            start_tick=1,
            start_time=datetime(2025, 1, 1, tzinfo=UTC),
            involved_sides=["blue", "red"],
            unit_ids={"blue-1", "red-1"},
        )
        with pytest.raises(RuntimeError, match="Targeting sensor has invalid condition-adjusted range evidence"):
            manager._resolve_targeting_decision(
                ctx=ctx,
                battle=battle,
                shooter=blue_1,
                ordinal=0,
                unit_index={"blue-1": blue_1, "red-1": red_1},
                member_ids=("blue-1", "red-1"),
                evidence_cache=_TargetingIntervalEvidenceCache(),
            )

    def test_picture_canonical_order_validation_rejects_out_of_order_decisions(self) -> None:
        d_red = TacticalTargetingDecision(
            engine_tick=1,
            logical_time_s=5.0,
            battle_id="b1",
            ordinal=0,
            shooter_id="red-1",
            shooter_side="red",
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
            disposition=TargetingDisposition.NO_CONTACT,
            authorized_standoff_m=0.0,
            hold_authorized=False,
            engagement_solution_valid=False,
            sensing_aware_standoff_enabled=True,
            fog_of_war_enabled=True,
        )
        d_blue = TacticalTargetingDecision(
            engine_tick=1,
            logical_time_s=5.0,
            battle_id="b1",
            ordinal=1,
            shooter_id="blue-1",
            shooter_side="blue",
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
            contact_source=d_red.contact_source,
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
            fire_control_source=d_red.fire_control_source,
            fire_control_sensor_source_equipment_index=None,
            fire_control_sensor_id=None,
            fire_control_sensor_modeled_role=None,
            fire_control_range_m=0.0,
            disposition=TargetingDisposition.NO_CONTACT,
            authorized_standoff_m=0.0,
            hold_authorized=False,
            engagement_solution_valid=False,
            sensing_aware_standoff_enabled=True,
            fog_of_war_enabled=True,
        )
        with pytest.raises(ValueError, match="not in canonical shooter order"):
            TacticalTargetingPicture(
                engine_tick=1,
                logical_time_s=5.0,
                battle_id="b1",
                fog_of_war_enabled=True,
                decisions=(d_red, d_blue),
            )
        p_blue = TacticalSelectionProvenance(
            engine_tick=1,
            logical_time_s=5.0,
            battle_id="b1",
            ordinal=0,
            shooter_id="blue-1",
            shooter_side="blue",
            selected_target_id=None,
            selection_mode=TargetSelectionPolicyMode.THREAT_SCORED,
            availability_tier=TargetingAvailabilityTier.NO_SOLUTION,
            disposition=TargetingDisposition.NO_CONTACT,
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
            fog_of_war_enabled=True,
        )
        with pytest.raises(ValueError, match="NO_SOLUTION provenance score inputs must all be zero"):
            TacticalSelectionProvenance(
                **{
                    **{f: getattr(p_blue, f) for f in p_blue.__slots__},
                    "composite_score": 1.0,
                }
            )


class TestBattleClusteringLargeScaleParity:
    """Verify cKDTree clustering and union-find pruning match brute-force connected components."""

    def test_candidate_close_pairs_large_count_matches_exact_boundary_and_order(self) -> None:
        rng = np.random.default_rng(12345)
        units: list[Unit] = []
        # Include exact 3-4-5 boundary pair (distance == 500.0) and >512 units to hit cKDTree branch.
        units.append(_make_unit("u_000", "blue", 0.0, 0.0))
        units.append(_make_unit("u_001", "red", 300.0, 400.0))
        units.append(_make_unit("u_002", "red", 300.0, 400.01))
        for idx in range(3, 600):
            side = "blue" if idx % 2 == 0 else "red"
            units.append(
                _make_unit(
                    f"u_{idx:03d}",
                    side,
                    float(rng.uniform(0.0, 6_000.0)),
                    float(rng.uniform(0.0, 6_000.0)),
                )
            )

        radius = 500.0
        pairs = BattleManager._candidate_close_pairs(units, radius)
        assert pairs == sorted(pairs)
        assert all(i < j for i, j in pairs)
        assert (0, 1) in pairs
        assert (0, 2) not in pairs

        # Cross-check against exact brute-force Euclidean pairs within radius.
        exact_pairs = set()
        for i in range(len(units)):
            ui = units[i]
            for j in range(i + 1, len(units)):
                uj = units[j]
                if math.hypot(ui.position.easting - uj.position.easting, ui.position.northing - uj.position.northing) <= radius:
                    exact_pairs.add((i, j))
        assert exact_pairs.issubset(set(pairs))
        for i, j in pairs:
            ui, uj = units[i], units[j]
            assert math.hypot(ui.position.easting - uj.position.easting, ui.position.northing - uj.position.northing) <= radius * (
                1.0 + 1e-11
            )

    def test_detect_engagement_large_cluster_matches_brute_force_components(self) -> None:
        rng = np.random.default_rng(2025)
        blue_units: list[Unit] = []
        red_units: list[Unit] = []
        # Create 3 well-separated clusters + 1 isolated blue-only cluster, total 600 units (> 512).
        cluster_centers = [(0.0, 0.0), (40_000.0, 0.0), (0.0, 40_000.0)]
        for c_idx, (cx, cy) in enumerate(cluster_centers):
            for k in range(80):
                parent = f"hq_b_{c_idx}_{k // 10}"
                blue_units.append(
                    _make_unit(
                        f"b_{c_idx}_{k:03d}",
                        "blue",
                        cx + float(rng.uniform(-1_200.0, 1_200.0)),
                        cy + float(rng.uniform(-1_200.0, 1_200.0)),
                        parent_id=parent,
                    )
                )
                red_units.append(
                    _make_unit(
                        f"r_{c_idx}_{k:03d}",
                        "red",
                        cx + 1_500.0 + float(rng.uniform(-1_200.0, 1_200.0)),
                        cy + float(rng.uniform(-1_200.0, 1_200.0)),
                        parent_id=f"hq_r_{c_idx}_{k // 10}",
                    )
                )
        # Add 120 isolated non-engaged units far away.
        for k in range(60):
            blue_units.append(_make_unit(f"b_iso_{k:03d}", "blue", 100_000.0 + k * 50.0, 100_000.0))
            red_units.append(_make_unit(f"r_iso_{k:03d}", "red", 200_000.0 + k * 50.0, 200_000.0))

        manager = BattleManager(BattleConfig(engagement_range_m=5_000.0))
        ts = datetime(2025, 1, 1, tzinfo=UTC)
        created = manager.detect_engagement(
            {"blue": blue_units, "red": red_units},
            timestamp=ts,
        )
        assert len(created) == 3

        # Compute exact brute-force connected components on the same 600 units.
        all_units = sorted(blue_units, key=lambda u: u.entity_id) + sorted(red_units, key=lambda u: u.entity_id)
        n = len(all_units)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for i in range(n):
            for j in range(i + 1, n):
                ui, uj = all_units[i], all_units[j]
                dist = math.hypot(ui.position.easting - uj.position.easting, ui.position.northing - uj.position.northing)
                if ui.side != uj.side:
                    thresh = 5_000.0
                else:
                    pa = getattr(ui, "parent_id", None)
                    pb = getattr(uj, "parent_id", None)
                    cmd_linked = pa is not None and pa == pb
                    thresh = 5_000.0 if cmd_linked else 2_500.0
                if dist <= thresh:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[max(ri, rj)] = min(ri, rj)

        comps: dict[int, set[str]] = {}
        side_map = {u.entity_id: u.side for u in all_units}
        for idx, u in enumerate(all_units):
            comps.setdefault(find(idx), set()).add(u.entity_id)
        expected_engaged = sorted(
            (comp for comp in comps.values() if len({side_map[uid] for uid in comp}) >= 2),
            key=lambda comp: (tuple(sorted({side_map[uid] for uid in comp})), min(comp), tuple(sorted(comp))),
        )
        assert [b.unit_ids for b in created] == expected_engaged


class TestProductionReplayAndCheckpointContinuation:
    """Verify bit-exact production replay and mid-run checkpoint continuation."""

    def test_suwalki_gap_replay_and_checkpoint_continuation_exact(self) -> None:
        scenario_path = DATA_DIR / "scenarios" / "suwalki_gap" / "scenario.yaml"
        prepared = SimulationRuntimeFactory().prepare(
            scenario_path,
            DATA_DIR,
            (AnalysisVariant(variant_id="slice1-replay"),),
        )

        def _build(max_ticks: int):
            return prepared.build(
                "slice1-replay",
                seed=42,
                max_ticks=max_ticks,
                record_events=True,
                strict_mode=True,
                engine_config=EngineConfig(max_ticks=max_ticks, snapshot_interval_ticks=0),
            )

        s1 = _build(20)
        for _ in range(12):
            assert s1.step() is False
        s2 = _build(20)
        for _ in range(12):
            assert s2.step() is False
        assert s1.engine.checkpoint() == s2.engine.checkpoint()
        assert s1.recorder is not None and s2.recorder is not None
        assert s1.recorder.get_state() == s2.recorder.get_state()

        # Checkpoint at tick 6, restore into a fresh session, continue 6 more ticks to tick 12.
        s_mid = _build(20)
        for _ in range(6):
            assert s_mid.step() is False
        mid_ckpt = s_mid.engine.checkpoint()

        s_resumed = _build(20)
        s_resumed.engine.restore(mid_ckpt)
        assert s_resumed.engine.checkpoint() == mid_ckpt
        for _ in range(6):
            assert s_resumed.step() is False
        assert s_resumed.engine.checkpoint() == s1.engine.checkpoint()
        assert s_resumed.recorder is not None
        assert s_resumed.recorder.get_state() == s1.recorder.get_state()
