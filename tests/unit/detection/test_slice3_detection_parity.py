"""Bit-exact parity and tamper-rejection tests for Slice 3 detection/FOW/RNG optimizations."""

from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
import math

import numpy as np
import pytest

from stochastic_warfare.core.indexed_rng import (
    FOWDecisionIdentity,
    FOWTargetKind,
    IndexedFOWRNG,
    IndexedRNGValidationError,
    _ReusablePhilox,
    encode_fow_decision,
)
from stochastic_warfare.core.types import Domain, ModuleId
from stochastic_warfare.detection.cadence import (
    TacticalAttachmentIdentity,
    TacticalCadenceAttachment,
    TacticalCadenceScheduler,
    TacticalObserverIdentity,
    _interval_plan_fingerprint,
)
from stochastic_warfare.detection.detection import DetectionScanHistory
from stochastic_warfare.detection.observer_support import (
    ObserverTrackSupportEvidence,
    ObserverTrackSupportIdentity,
    ObserverTrackSupportState,
    _observer_track_supports_fingerprint,
    _require_covariance,
)
from stochastic_warfare.detection.sensor_roles import SensorModeledRole
from stochastic_warfare.detection.sensors import SensorDefinition, SensorInstance, SensorType


def _attachment_identity(index: int, *, side: str = "blue") -> TacticalAttachmentIdentity:
    return TacticalAttachmentIdentity(
        reporting_side=side,
        observer_unit_id=f"{side}-unit-{index:04d}",
        source_equipment_index=index % 4,
        sensor_id="fire-control-radar",
        modeled_role=SensorModeledRole.FIRE_CONTROL_RADAR.value,
    )


def _support_state(
    *,
    covariance: tuple[tuple[float, ...], ...] = (
        (25.0, 3.0, 0.0, 0.0),
        (3.0, 16.0, 0.0, 0.0),
        (0.0, 0.0, 100.0, 0.0),
        (0.0, 0.0, 0.0, 100.0),
    ),
) -> ObserverTrackSupportState:
    return ObserverTrackSupportState(
        identity=ObserverTrackSupportIdentity(
            attachment_identity=_attachment_identity(1),
            target_id="red-target-0001",
        ),
        fusion_track_id="fow-track-0001",
        sensor_type=SensorType.RADAR,
        observation_ordinal=0,
        observation_time_s=5.0,
        native_period=3,
        native_phase_residue=0,
        native_due_ordinal=3,
        position_m=(1000.0, 2000.0),
        velocity_mps=(5.0, -2.5),
        covariance=covariance,  # type: ignore[arg-type]
    )


def test_cadence_plan_o1_index_parity_immutability_and_tamper() -> None:
    scheduler = TacticalCadenceScheduler()
    identities = [_attachment_identity(i) for i in range(512)]
    attachments = [
        TacticalCadenceAttachment(
            identity=identity,
            native_period=2,
            lod_period=1,
            operational=True,
        )
        for identity in identities
    ]
    plan = scheduler.stage_interval(attachments)
    copied_plan = replace(plan)
    assert copied_plan == plan
    assert hash(copied_plan) == hash(plan)
    deep_plan = copy.deepcopy(plan)
    assert deep_plan.decisions == plan.decisions
    assert deep_plan.staged_states == plan.staged_states
    assert deep_plan.decision_for(identities[127]) == plan.decision_for(identities[127])
    assert deep_plan.state_for(identities[127]) == plan.state_for(identities[127])

    for idx in (0, 1, 127, 255, 511):
        ident = identities[idx]
        expected_decision = next(d for d in plan.decisions if d.identity == ident)
        expected_state = next(s for s in plan.staged_states if s.identity == ident)
        assert plan.decision_for(ident) is expected_decision
        assert plan.state_for(ident) is expected_state

    missing = _attachment_identity(9999)
    with pytest.raises(KeyError):
        plan.decision_for(missing)
    with pytest.raises(KeyError):
        plan.state_for(missing)
    with pytest.raises(KeyError):
        plan.decision_for(["unhashable"])  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        plan.state_for({"unhashable": 1})  # type: ignore[arg-type]

    fp_before = _interval_plan_fingerprint(plan)
    object.__setattr__(plan.decisions[0], "operational", 1)
    assert _interval_plan_fingerprint(plan) != fp_before
    object.__setattr__(plan.decisions[0], "operational", True)
    assert _interval_plan_fingerprint(plan) == fp_before
    scheduler.abort_interval(plan)


def test_cadence_identity_deepcopy_detaches_subclasses_and_preserves_memo() -> None:
    class MutableStr(str):
        tags: list[str]

    class MutableInt(int):
        tags: list[str]

    side = MutableStr("blue")
    side.tags = ["orig"]
    idx = MutableInt(3)
    idx.tags = ["orig-idx"]
    ident = TacticalAttachmentIdentity(
        reporting_side="blue",
        observer_unit_id="u-1",
        source_equipment_index=3,
        sensor_id="radar",
        modeled_role="fire_control_radar",
    )
    object.__setattr__(ident, "reporting_side", side)
    object.__setattr__(ident, "source_equipment_index", idx)

    pair = copy.deepcopy((ident, ident))
    assert pair[0] is pair[1]
    assert pair[0] is not ident
    assert pair[0].reporting_side is not side
    assert pair[0].source_equipment_index is not idx
    pair[0].reporting_side.tags.append("copy")  # type: ignore[attr-defined]
    pair[0].source_equipment_index.tags.append("copy")  # type: ignore[attr-defined]
    assert side.tags == ["orig"]
    assert idx.tags == ["orig-idx"]

    obs = TacticalObserverIdentity(reporting_side="blue", observer_unit_id="u-1")
    obs_pair = copy.deepcopy((obs, obs))
    assert obs_pair[0] is obs_pair[1]
    assert obs_pair[0] is not obs


def test_sensor_supports_target_domain_cache_parity_and_live_drift() -> None:
    defn = SensorDefinition(
        sensor_id="radar-cache-test",
        sensor_type="RADAR",
        display_name="Radar Cache Test",
        max_range_m=20_000.0,
        detection_threshold=5.0,
        target_domains=["ground", "NAVAL"],
    )
    sensor = SensorInstance(defn)

    assert sensor.supports_target_domain(Domain.GROUND) is True
    assert sensor.supports_target_domain(Domain.NAVAL) is True
    assert sensor.supports_target_domain(Domain.AERIAL) is False
    assert sensor.supports_target_domain("ground") is True
    assert sensor.supports_target_domain("AERIAL") is False

    # In-place list mutation must invalidate cache immediately.
    sensor.definition.target_domains[:] = ["AERIAL"]
    assert sensor.supports_target_domain(Domain.GROUND) is False
    assert sensor.supports_target_domain(Domain.AERIAL) is True
    assert sensor.supports_target_domain("aerial") is True

    # Empty target_domains allows all domains.
    sensor.definition.target_domains.clear()
    for domain in Domain:
        assert sensor.supports_target_domain(domain) is True

    # Definition replacement must invalidate cache immediately.
    sensor.definition = SensorDefinition(
        sensor_id="radar-cache-test-2",
        sensor_type="RADAR",
        display_name="Replacement",
        max_range_m=10_000.0,
        detection_threshold=5.0,
        target_domains=["SUBMARINE"],
    )
    assert sensor.supports_target_domain(Domain.SUBMARINE) is True
    assert sensor.supports_target_domain(Domain.GROUND) is False

    # Error contracts remain exact.
    with pytest.raises(TypeError):
        sensor.supports_target_domain("")
    with pytest.raises(TypeError):
        sensor.supports_target_domain(" GROUND ")
    with pytest.raises(TypeError):
        sensor.supports_target_domain(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        sensor.supports_target_domain("ORBITAL")


def test_observer_support_covariance_fast_path_matches_eigvalsh_and_rejects_invalid() -> None:
    rng = np.random.default_rng(2026)

    # 1. Block-diagonal 2x2+2x2 and dense 4x4 PD matrices match NumPy symmetrization bit-for-bit.
    for i in range(100):
        if i < 50:
            a = rng.normal(size=(2, 2))
            b = rng.normal(size=(2, 2))
            p = np.zeros((4, 4), dtype=np.float64)
            p[:2, :2] = a @ a.T + np.eye(2) * 0.5
            p[2:, 2:] = b @ b.T + np.eye(2) * 0.5
        else:
            a = rng.normal(size=(4, 4))
            p = a @ a.T + np.eye(4) * 0.5
        p[0, 1] += 1e-13  # within symmetry tolerance
        raw = tuple(tuple(float(x) for x in row) for row in p)
        actual = _require_covariance(raw, label="cov")
        expected_arr = (p + p.T) * 0.5
        expected = tuple(tuple(float(x) for x in row) for row in expected_arr)
        assert actual == expected

    # 2. Rank-deficient (singular) PSD matrix falls back to eigvalsh and succeeds.
    singular = (
        (4.0, 2.0, 0.0, 0.0),
        (2.0, 1.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    )
    assert _require_covariance(singular, label="singular") == singular

    # 3. Non-PSD matrices (block-diagonal and dense) fail closed.
    for bad in (
        (
            (1.0, 2.0, 0.0, 0.0),
            (2.0, 1.0, 0.0, 0.0),
            (0.0, 0.0, 1.0, 0.0),
            (0.0, 0.0, 0.0, 1.0),
        ),
        (
            (1.0, 0.0, 2.0, 0.0),
            (0.0, 1.0, 0.0, 0.0),
            (2.0, 0.0, 1.0, 0.0),
            (0.0, 0.0, 0.0, 1.0),
        ),
    ):
        with pytest.raises(ValueError, match="positive semidefinite"):
            _require_covariance(bad, label="bad")

    # 4. Asymmetric beyond tolerance and negative diagonal fail closed.
    with pytest.raises(ValueError, match="symmetric"):
        _require_covariance(
            (
                (4.0, 1.0, 0.0, 0.0),
                (0.0, 4.0, 0.0, 0.0),
                (0.0, 0.0, 4.0, 0.0),
                (0.0, 0.0, 0.0, 4.0),
            ),
            label="asym",
        )
    with pytest.raises(ValueError, match="negative diagonal"):
        _require_covariance(
            (
                (-1.0, 0.0, 0.0, 0.0),
                (0.0, 1.0, 0.0, 0.0),
                (0.0, 0.0, 1.0, 0.0),
                (0.0, 0.0, 0.0, 1.0),
            ),
            label="neg",
        )


def test_observer_support_deepcopy_and_fingerprint_tamper_detection() -> None:
    state = _support_state()
    evidence = state.project(
        projection_ordinal=1,
        projection_time_s=10.0,
        process_noise_std_mps2=2.0,
    )
    assert isinstance(evidence, ObserverTrackSupportEvidence)

    copied_pair = copy.deepcopy((state, state))
    assert copied_pair[0] is copied_pair[1]
    assert copied_pair[0] is not state
    assert copied_pair[0].identity is not state.identity
    assert copied_pair[0].identity.attachment_identity is not state.identity.attachment_identity
    assert copied_pair[0] == state

    copied_ev = copy.deepcopy(evidence)
    assert copied_ev is not evidence
    assert copied_ev.identity is not evidence.identity
    assert copied_ev == evidence

    fp_base = _observer_track_supports_fingerprint((copied_pair[0],))
    # Nested mutation changes fingerprint.
    object.__setattr__(copied_pair[0].identity.attachment_identity, "sensor_id", "mutated")
    assert _observer_track_supports_fingerprint((copied_pair[0],)) != fp_base
    object.__setattr__(copied_pair[0].identity.attachment_identity, "sensor_id", "fire-control-radar")
    assert _observer_track_supports_fingerprint((copied_pair[0],)) == fp_base

    # Single-ULP float tamper changes fingerprint.
    orig_pos = copied_pair[0].position_m
    object.__setattr__(
        copied_pair[0],
        "position_m",
        (math.nextafter(orig_pos[0], math.inf), orig_pos[1]),
    )
    assert _observer_track_supports_fingerprint((copied_pair[0],)) != fp_base

    # NaN tamper rejects via ValueError just like json.dumps(..., allow_nan=False).
    object.__setattr__(copied_pair[0], "position_m", (float("nan"), orig_pos[1]))
    with pytest.raises(ValueError):
        _observer_track_supports_fingerprint((copied_pair[0],))


def test_scan_history_fingerprint_and_seal_parity_and_tamper_detection() -> None:
    history = DetectionScanHistory()
    raw = {
        ("legacy-sensor", "legacy-target"): 2,
        ('quoted"sensor', "back\\slash\tcontrol"): 1,
        ("blue", "obs-01", 0, "radar", "tgt-01"): 3,
        ("blue", "obs-01", 0, "radar", "tgt-02"): 4,
        ("red", "obs-ü", 1, "thermal", "tgt-α"): 1,
    }
    snap = history._stage_fow_values(raw)
    ref_payload = [
        {
            "scan_identity": (
                None
                if entry.scan_identity is None
                else {
                    "side": entry.scan_identity.side,
                    "observer_unit_id": entry.scan_identity.observer_unit_id,
                    "source_equipment_index": entry.scan_identity.source_equipment_index,
                }
            ),
            "sensor_id": entry.sensor_id,
            "target_id": entry.target_id,
            "count": entry.count,
        }
        for entry in snap.entries
    ]
    ref_fp = hashlib.sha256(
        json.dumps(ref_payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert snap._fingerprint == ref_fp
    assert DetectionScanHistory.fingerprint(snap.entries) == ref_fp

    # Test exact-builtin seal fast path and adversarial tamper detection.
    exact_counts = {
        ("blue", "obs-01", 0, "radar", "tgt-01"): 1,
        ("red", "obs-02", 1, "visual", "tgt-02"): 2,
    }
    history._commit_prevalidated_values(dict(exact_counts), exact_builtin_sealed=True)
    baseline = history._snapshot_values()
    assert baseline == exact_counts
    assert history._live_values_equal(baseline) is True

    # Bool substitution for int (1 == True) MUST break seal and fail equality!
    first_key = next(iter(exact_counts))
    history._counts[first_key] = True  # type: ignore[assignment]
    assert history._live_values_equal(baseline) is False
    with pytest.raises(ValueError):
        history._snapshot_values()

    # Equal-but-distinct tuple key replacement breaks seal identity check (still valid if exact-builtin).
    history._commit_prevalidated_values(dict(exact_counts), exact_builtin_sealed=True)
    replacement_key = tuple(list(first_key))
    assert replacement_key is not first_key
    del history._counts[first_key]
    history._counts[replacement_key] = 1  # type: ignore[index]
    assert history._matches_seal(history._counts) is False
    assert history._live_values_equal(baseline) is True

    # Mutating entry count to bool changes fingerprint.
    tampered_entry = copy.deepcopy(snap.entries[0])
    object.__setattr__(tampered_entry, "count", True)
    assert DetectionScanHistory.fingerprint((tampered_entry,) + snap.entries[1:]) != ref_fp


def test_indexed_rng_prefix_cache_and_philox_parity() -> None:
    rng = IndexedFOWRNG(42_4242)
    allocation = rng.begin_interval(
        module=ModuleId.DETECTION,
        engine_tick=7,
        reporting_sides=("blue", "red"),
    )
    blue = allocation.acquire_side("blue")
    red = allocation.acquire_side("red")

    # Multiple targets sharing the same attachment exercise the attachment-prefix cache.
    identities = [
        FOWDecisionIdentity(
            engine_tick=7,
            reporting_side="blue",
            observer_unit_id="blue-001",
            source_equipment_index=2,
            sensor_id="apg68_radar",
            modeled_role="fire_control_radar",
            target_kind=FOWTargetKind.UNIT,
            target_id=f"red-{idx:03d}",
        )
        for idx in range(25)
    ] + [
        FOWDecisionIdentity(
            engine_tick=7,
            reporting_side="red",
            observer_unit_id="red-001",
            source_equipment_index=0,
            sensor_id="mk1_eyeball",
            modeled_role="visual_observation",
            target_kind=FOWTargetKind.DECOY,
            target_id="decoy-01",
            opportunity_ordinal=3,
        )
    ]

    ref_philox = _ReusablePhilox(rng.key)
    for ident in identities:
        handle = blue if ident.reporting_side == "blue" else red
        decision = handle.issue(ident)
        expected_preimage = encode_fow_decision(ident)
        assert decision._issued_preimage(ident) == expected_preimage
        expected_counter = hashlib.sha256(expected_preimage).digest()[:24] + (7).to_bytes(8, "big")
        assert decision.counter == expected_counter
        # Verify Philox output against a fresh independent Philox bit generator.
        fresh_bg = np.random.Philox(
            counter=int.from_bytes(expected_counter, "big"),
            key=int.from_bytes(rng.key, "big"),
        )
        expected_raw = tuple(int(v) for v in fresh_bg.random_raw(4))
        assert decision.raw_lanes == expected_raw
        assert ref_philox.draw_block(expected_counter) == expected_raw
        decision.detection_uniform(probability=0.5)
        if decision.detection_succeeded:
            decision.identification_uniform(detection_succeeded=True)

    blue_entries = blue.complete()
    red_entries = red.complete()
    assert len(blue_entries) == 25
    assert len(red_entries) == 1
    record = rng.commit_interval(allocation)
    assert record.committed_entry_count == 26
    assert record.committed_interval_count == 1

    # Invalid str subclass in cached path still fails closed.
    class SubStr(str):
        pass

    alloc2 = rng.begin_interval(module=ModuleId.DETECTION, engine_tick=8, reporting_sides=("blue",))
    b2 = alloc2.acquire_side("blue")
    bad_ident = replace(identities[0], engine_tick=8, target_id=SubStr("red-000"))
    with pytest.raises(IndexedRNGValidationError):
        b2.issue(bad_ident)
