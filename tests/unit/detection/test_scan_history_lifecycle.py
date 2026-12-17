"""Unit contract tests for Phase 138 (REM-051) typed scan-history lifecycle."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import numpy as np
import pytest

from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.detection import (
    BattleScanPruneScope,
    DetectionConfig,
    DetectionEngine,
    DetectionScanCountEntry,
    DetectionScanHistory,
    DetectionScanIdentity,
    DetectionScanKey,
    ScanHistoryPruneReceipt,
)
from stochastic_warfare.detection.fog_of_war import (
    FogOfWarManager,
    FogOfWarScanPrunePlan,
    FogOfWarSensorBinding,
)
from stochastic_warfare.detection.sensors import SensorDefinition, SensorInstance
from stochastic_warfare.detection.signatures import SignatureProfile, VisualSignature


def _key(
    side: str = "blue",
    observer: str = "blue_a",
    eq_idx: int = 0,
    sensor_id: str = "thermal_sight",
    target: str = "red_a",
) -> DetectionScanKey:
    return DetectionScanKey(
        side=side,
        observer_unit_id=observer,
        source_equipment_index=eq_idx,
        sensor_id=sensor_id,
        target_id=target,
    )


def _manager(seed: int = 138) -> FogOfWarManager:
    rng = np.random.Generator(np.random.PCG64(seed))
    det = DetectionEngine(
        rng=rng,
        config=DetectionConfig(enable_integration_gain=True),
    )
    return FogOfWarManager(detection_engine=det, rng=rng)


def _sensor(sensor_id: str = "thermal_sight") -> SensorInstance:
    return SensorInstance(
        SensorDefinition(
            sensor_id=sensor_id,
            sensor_type="VISUAL",
            display_name="Sight",
            max_range_m=10_000.0,
            detection_threshold=3.0,
        )
    )


def _sig() -> SignatureProfile:
    return SignatureProfile(
        profile_id="tank",
        unit_type="tank",
        visual=VisualSignature(cross_section_m2=8.0, camouflage_factor=1.0),
    )


# ---------------------------------------------------------------------------
# DetectionScanKey & BattleScanPruneScope validation
# ---------------------------------------------------------------------------


class _StrSubclass(str):
    pass


class TestDetectionScanKeyAndScope:
    def test_scan_key_round_trip_and_canonical_order(self) -> None:
        key = _key("blue", "blue_0001", 2, "flir_gen2", "red_0001")
        assert key.as_tuple() == ("blue", "blue_0001", 2, "flir_gen2", "red_0001")
        assert key.scan_identity == DetectionScanIdentity("blue", "blue_0001", 2)
        entry = key.to_entry(3)
        assert DetectionScanKey.from_entry(entry) == key
        assert DetectionScanKey.from_tuple(key.as_tuple()) == key

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"side": ""},
            {"side": " blue"},
            {"side": "blue\ud800"},
            {"side": _StrSubclass("blue")},
            {"observer_unit_id": ""},
            {"observer_unit_id": "u "},
            {"source_equipment_index": -1},
            {"source_equipment_index": True},
            {"source_equipment_index": 1.0},
            {"sensor_id": ""},
            {"target_id": ""},
            {"target_id": " red"},
        ],
    )
    def test_scan_key_rejects_malformed_fields(self, kwargs: dict[str, object]) -> None:
        base: dict[str, object] = {
            "side": "blue",
            "observer_unit_id": "blue_a",
            "source_equipment_index": 0,
            "sensor_id": "sight",
            "target_id": "red_a",
        }
        base.update(kwargs)
        with pytest.raises(ValueError):
            DetectionScanKey(**base)  # type: ignore[arg-type]

    def test_from_entry_rejects_legacy_two_tuple_entry(self) -> None:
        legacy = DetectionScanCountEntry(
            scan_identity=None,
            sensor_id="sight",
            target_id="red_a",
            count=2,
        )
        with pytest.raises(ValueError, match="no observer scan identity"):
            DetectionScanKey.from_entry(legacy)

    def test_battle_scope_rejects_invalid_and_overlapping_memberships(self) -> None:
        with pytest.raises(ValueError, match="battle_id"):
            BattleScanPruneScope(
                battle_id=" ",
                participant_unit_ids=frozenset({"b1", "r1"}),
            )
        with pytest.raises(TypeError, match="frozenset"):
            BattleScanPruneScope(
                battle_id="battle_0000",
                participant_unit_ids={"b1", "r1"},  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError, match="non-empty"):
            BattleScanPruneScope(
                battle_id="battle_0000",
                participant_unit_ids=frozenset(),
            )
        with pytest.raises(ValueError, match="subset of participant_unit_ids"):
            BattleScanPruneScope(
                battle_id="battle_0000",
                participant_unit_ids=frozenset({"b1", "r1"}),
                retired_unit_ids=frozenset({"r2"}),
            )
        with pytest.raises(ValueError, match="overlap surviving active"):
            BattleScanPruneScope(
                battle_id="battle_0000",
                participant_unit_ids=frozenset({"b1", "r1"}),
                protected_unit_ids=frozenset({"r1", "b2"}),
            )


# ---------------------------------------------------------------------------
# DetectionScanHistory lifecycle owner
# ---------------------------------------------------------------------------


class TestDetectionScanHistoryOwner:
    def test_create_update_expire_and_battle_prune_scoping(self) -> None:
        history = DetectionScanHistory()
        k_a_br = _key("blue", "blue_a", 0, "sight", "red_a")
        k_a_rb = _key("red", "red_a", 1, "sight", "blue_a")
        k_b_br = _key("blue", "blue_b", 0, "sight", "red_b")
        k_rear_to_dead_a = _key("blue", "blue_rear", 0, "radar", "red_a")
        k_rear_to_live_a = _key("red", "red_rear", 0, "radar", "blue_a")
        k_live_a_to_b = _key("blue", "blue_a", 2, "radar", "red_b")
        k_rear_pair = _key("blue", "blue_rear", 0, "radar", "red_rear")

        assert history.get_count(k_a_br) == 0
        assert history.record_scan(k_a_br) == 1
        assert history.record_scan(k_a_br) == 2
        assert history.record_scan(k_a_rb) == 1
        assert history.record_scan(k_b_br) == 1
        assert history.record_scan(k_b_br) == 2
        assert history.record_scan(k_b_br) == 3
        assert history.record_scan(k_rear_to_dead_a) == 1
        assert history.record_scan(k_rear_to_live_a) == 1
        assert history.record_scan(k_live_a_to_b) == 1
        assert history.record_scan(k_rear_pair) == 1
        assert history.record_legacy_scan("legacy_sensor", "red_a") == 1

        # Battle A resolves with red_a destroyed and blue_a surviving; Battle B active
        scope = BattleScanPruneScope(
            battle_id="battle_0000",
            participant_unit_ids=frozenset({"blue_a", "red_a"}),
            retired_unit_ids=frozenset({"red_a"}),
            protected_unit_ids=frozenset({"blue_b", "red_b"}),
        )
        receipt = history.prune_battle(scope)
        assert isinstance(receipt, ScanHistoryPruneReceipt)
        assert receipt.battle_id == "battle_0000"
        pruned_keys = {DetectionScanKey.from_entry(e) for e in receipt.pruned_entries}
        assert pruned_keys == {k_a_br, k_a_rb, k_rear_to_dead_a}
        assert receipt.pruned_count == 3

        # Battle B, active-survivor cross-observation, unrelated rear pair, and legacy 2-tuple survive
        assert history.get_count(k_a_br) == 0
        assert history.get_count(k_a_rb) == 0
        assert history.get_count(k_rear_to_dead_a) == 0
        assert history.get_count(k_b_br) == 3
        assert history.get_count(k_rear_to_live_a) == 1
        assert history.get_count(k_live_a_to_b) == 1
        assert history.get_count(k_rear_pair) == 1
        assert history.get_state()["legacy_sensor:red_a"] == 1

        # Duplicate resolution is an exact idempotent no-op
        second_receipt = history.prune_battle(scope)
        assert second_receipt.pruned_count == 0
        assert second_receipt.remaining_count == receipt.remaining_count

        # Explicit identity expiration removes exact key and ignores absent keys
        expire_receipt = history.expire_keys([k_live_a_to_b, k_a_br])
        assert expire_receipt.battle_id is None
        assert expire_receipt.pruned_count == 1
        assert DetectionScanKey.from_entry(expire_receipt.pruned_entries[0]) == k_live_a_to_b
        assert history.get_count(k_live_a_to_b) == 0
        assert history.get_count(k_b_br) == 3

        # Explicit unit expiration removes all 5-tuple entries referencing blue_rear
        unit_receipt = history.expire_units(["blue_rear"])
        assert unit_receipt.pruned_count == 1
        assert DetectionScanKey.from_entry(unit_receipt.pruned_entries[0]) == k_rear_pair
        assert history.get_count(k_rear_pair) == 0
        assert history.get_count(k_b_br) == 3

    def test_expire_keys_and_units_reject_invalid_input_atomically(self) -> None:
        history = DetectionScanHistory()
        k1 = _key("blue", "blue_a", 0, "sight", "red_a")
        history.record_scan(k1)
        before = history.get_state()

        with pytest.raises(TypeError, match="DetectionScanKey"):
            history.expire_keys([k1, ("blue", "blue_a", 0, "sight", "red_a")])  # type: ignore[list-item]
        assert history.get_state() == before

        with pytest.raises(ValueError, match="Expired unit_id"):
            history.expire_units(["blue_a", ""])
        assert history.get_state() == before

    def test_detection_engine_uses_single_scan_history_owner(self) -> None:
        rng = np.random.Generator(np.random.PCG64(7))
        engine = DetectionEngine(
            rng=rng,
            config=DetectionConfig(enable_integration_gain=True),
        )
        sensor = _sensor("s1")
        sig = _sig()
        ident = DetectionScanIdentity("blue", "blue_a", 3)
        r1 = engine.check_detection(
            Position(0.0, 0.0, 0.0),
            Position(2000.0, 0.0, 0.0),
            sensor,
            sig,
            target_id="red_a",
            scan_identity=ident,
        )
        r2 = engine.check_detection(
            Position(0.0, 0.0, 0.0),
            Position(2000.0, 0.0, 0.0),
            sensor,
            sig,
            target_id="red_a",
            scan_identity=ident,
        )
        key = _key("blue", "blue_a", 3, "s1", "red_a")
        assert engine.scan_history.get_count(key) == 2
        assert r2.snr_db > r1.snr_db

        # Pruning via scan_history resets integration gain back to scan 1 SNR
        engine.scan_history.expire_keys([key])
        assert engine.scan_history.get_count(key) == 0
        r3 = engine.check_detection(
            Position(0.0, 0.0, 0.0),
            Position(2000.0, 0.0, 0.0),
            sensor,
            sig,
            target_id="red_a",
            scan_identity=ident,
        )
        assert r3.snr_db == pytest.approx(r1.snr_db)


# ---------------------------------------------------------------------------
# FogOfWarManager staged scan-history lifecycle transaction
# ---------------------------------------------------------------------------


class TestFogOfWarScanPruneTransaction:
    def test_prepare_validate_commit_abort_and_idempotence(self) -> None:
        fog = _manager(138)
        k_a = _key("blue", "blue_a", 0, "sight", "red_a")
        k_b = _key("blue", "blue_b", 0, "sight", "red_b")
        fog._detection.scan_history.record_scan(k_a)
        fog._detection.scan_history.record_scan(k_a)
        fog._detection.scan_history.record_scan(k_b)
        rng_before = copy.deepcopy(fog._rng.bit_generator.state)

        scope = BattleScanPruneScope(
            battle_id="battle_0000",
            participant_unit_ids=frozenset({"blue_a", "red_a"}),
            retired_unit_ids=frozenset({"red_a"}),
            protected_unit_ids=frozenset({"blue_b", "red_b"}),
        )
        # Prepare does NOT mutate live state
        plan = fog.prepare_battle_scan_prune(
            scope,
            expected_detection_engine=fog._detection,
            expected_rng=fog._rng,
        )
        assert isinstance(plan, FogOfWarScanPrunePlan)
        assert plan.pruned_count == 1
        assert plan.surviving_count == 1
        assert fog.get_scan_count(k_a) == 2
        assert fog.get_scan_count(k_b) == 1

        # Active prune blocks checkpoints, updates, witness clear, and second prune
        with pytest.raises(RuntimeError, match="active scan-history prune"):
            fog.get_state()
        with pytest.raises(RuntimeError, match="scan-history prune is already active"):
            fog.begin_update_transaction(("blue",))
        with pytest.raises(RuntimeError, match="scan-history prune"):
            fog.prepare_witness_clear()
        with pytest.raises(RuntimeError, match="scan-history prune is already active"):
            fog.prepare_battle_scan_prune(scope)
        with pytest.raises(RuntimeError, match="scan-history prune"):
            fog.expire_scan_history_identities([k_a])

        # Abort cleanly discards plan without mutating scan counts
        fog.abort_battle_scan_prune(plan)
        assert fog.get_scan_count(k_a) == 2
        assert fog.get_scan_count(k_b) == 1
        with pytest.raises(ValueError, match="foreign or stale"):
            fog.commit_prepared_battle_scan_prune(plan)

        # Fresh prepare + commit removes ONLY Battle A identity, zero RNG advance
        receipt = fog.prune_battle_scan_history(
            scope,
            expected_detection_engine=fog._detection,
            expected_rng=fog._rng,
        )
        assert receipt.battle_id == "battle_0000"
        assert receipt.pruned_count == 1
        assert receipt.remaining_count == 1
        assert fog.get_scan_count(k_a) == 0
        assert fog.get_scan_count(k_b) == 1
        assert fog._rng.bit_generator.state == rng_before

        # Duplicate prune is an exact no-op
        dup = fog.prune_battle_scan_history(scope)
        assert dup.pruned_count == 0
        assert dup.remaining_count == 1
        assert fog.get_scan_count(k_b) == 1

    def test_tampered_foreign_and_concurrently_mutated_plans_reject_atomically(self) -> None:
        fog_a = _manager(11)
        fog_b = _manager(22)
        k_a = _key("blue", "blue_a", 0, "sight", "red_a")
        k_b = _key("blue", "blue_b", 0, "sight", "red_b")
        fog_a._detection.scan_history.record_scan(k_a)
        fog_a._detection.scan_history.record_scan(k_b)
        scope = BattleScanPruneScope(
            battle_id="battle_0000",
            participant_unit_ids=frozenset({"blue_a", "red_a"}),
        )

        # Foreign plan rejects without touching fog_b
        plan_a = fog_a.prepare_battle_scan_prune(scope)
        with pytest.raises(ValueError, match="foreign or stale"):
            fog_b.commit_prepared_battle_scan_prune(plan_a)
        with pytest.raises(ValueError, match="foreign or stale"):
            fog_b.abort_battle_scan_prune(plan_a)

        # Tampered fingerprint rejects without mutation
        original_fp = plan_a._fingerprint
        object.__setattr__(plan_a, "_fingerprint", "tampered")
        with pytest.raises(ValueError, match="was mutated"):
            fog_a.commit_prepared_battle_scan_prune(plan_a)
        assert fog_a.get_scan_count(k_a) == 1
        object.__setattr__(plan_a, "_fingerprint", original_fp)

        # Concurrent live mutation between prepare and commit rejects atomically
        fog_a._detection.scan_history.record_scan(k_a)
        with pytest.raises(RuntimeError, match="scan history changed before prepared battle prune"):
            fog_a.commit_prepared_battle_scan_prune(plan_a)
        assert fog_a.get_scan_count(k_a) == 2
        assert fog_a.get_scan_count(k_b) == 1
        fog_a.abort_battle_scan_prune(plan_a)

    def test_detached_or_invalid_owner_fails_closed_before_mutation(self) -> None:
        fog = _manager(44)
        k_a = _key("blue", "blue_a", 0, "sight", "red_a")
        fog._detection.scan_history.record_scan(k_a)
        scope = BattleScanPruneScope(
            battle_id="battle_0000",
            participant_unit_ids=frozenset({"blue_a", "red_a"}),
        )
        other_det = DetectionEngine(rng=np.random.Generator(np.random.PCG64(99)))
        other_rng = np.random.Generator(np.random.PCG64(100))

        with pytest.raises(ValueError, match="context DetectionEngine owner"):
            fog.prune_battle_scan_history(scope, expected_detection_engine=other_det)
        with pytest.raises(ValueError, match="DETECTION generator"):
            fog.prune_battle_scan_history(scope, expected_rng=other_rng)
        assert fog.get_scan_count(k_a) == 1

        # Corrupted _detection or _scan_history owner rejects
        orig_det = fog._detection
        fog._detection = SimpleNamespace()  # type: ignore[assignment]
        with pytest.raises(ValueError, match="exact DetectionEngine"):
            fog.prune_battle_scan_history(scope)
        fog._detection = orig_det

        orig_history = fog._detection._scan_history
        fog._detection._scan_history = SimpleNamespace()  # type: ignore[assignment]
        with pytest.raises(ValueError, match="exact DetectionScanHistory"):
            fog.prune_battle_scan_history(scope)
        fog._detection._scan_history = orig_history
        assert fog.get_scan_count(k_a) == 1

        # Clean retry succeeds after repair
        receipt = fog.prune_battle_scan_history(
            scope,
            expected_detection_engine=fog._detection,
            expected_rng=fog._rng,
        )
        assert receipt.pruned_count == 1
        assert fog.get_scan_count(k_a) == 0

    def test_stage_state_cross_validates_5tuple_scan_counts_against_roster_and_attachments(
        self,
    ) -> None:
        fog = _manager(55)
        valid_key = _key("blue", "blue_1", 2, "flir", "red_1")
        fog._detection.scan_history.record_scan(valid_key)
        base_state = fog.get_state()

        expected_sides = {"blue", "red"}
        expected_target_sides = {"blue_1": "blue", "red_1": "red"}
        expected_bindings = (
            FogOfWarSensorBinding(
                side="blue",
                unit_id="blue_1",
                source_equipment_index=2,
                sensor_id="flir",
                modeled_role="surface_search",
                sensor_type="THERMAL",
            ),
        )
        # Valid state stages cleanly
        plan = fog.stage_state(
            base_state,
            expected_sides=expected_sides,
            expected_target_sides=expected_target_sides,
            expected_sensor_bindings=expected_bindings,
        )
        assert len(plan.scan_counts) == 1

        cases = [
            (
                'observer-v1:["green","blue_1",2,"flir","red_1"]',
                "unknown reporting side",
            ),
            (
                'observer-v1:["blue","red_1",2,"flir","blue_1"]',
                "observer does not belong to its reporting side",
            ),
            (
                'observer-v1:["blue","blue_1",2,"flir","ghost_target"]',
                "absent from the staged roster",
            ),
            (
                'observer-v1:["blue","blue_1",2,"flir","blue_1"]',
                "hostile to the reporting side",
            ),
            (
                'observer-v1:["blue","blue_1",9,"flir","red_1"]',
                "exact observer sensor attachment",
            ),
            (
                'observer-v1:["blue","blue_1",2,"wrong_sensor","red_1"]',
                "exact observer sensor attachment",
            ),
        ]
        for bad_key, match in cases:
            corrupt = copy.deepcopy(base_state)
            corrupt["scan_counts"] = {bad_key: 1}
            with pytest.raises(ValueError, match=match):
                fog.stage_state(
                    corrupt,
                    expected_sides=expected_sides,
                    expected_target_sides=expected_target_sides,
                    expected_sensor_bindings=expected_bindings,
                )
        # Live state remained untouched after all rejections
        assert fog.get_state() == base_state
