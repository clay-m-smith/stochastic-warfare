"""Bit-exact parity, boundary, and tamper-rejection tests for Wave B1 brigade optimizations."""

from __future__ import annotations

import copy
import gc
import hashlib
import json
import math
import weakref

import numpy as np
import pytest

from stochastic_warfare.core.indexed_rng import (
    FOWDecisionIdentity,
    FOWTargetKind,
    IndexedFOWRNG,
    IndexedRNGLifecycleError,
    IndexedRNGValidationError,
    _LazyIndexedAdjudications,
    _LazyIndexedEntries,
    _ReusablePhilox,
)
from stochastic_warfare.core.types import Domain, ModuleId, Position
from stochastic_warfare.detection.cadence import (
    TacticalAttachmentIdentity,
    TacticalCadenceAttachment,
    TacticalCadenceScheduler,
    TacticalObserverIdentity,
    _detached_cadence_state_graph,
    _interval_plan_fingerprint,
)
from stochastic_warfare.detection.detection import (
    DetectionConfig,
    DetectionDecisionStage,
    DetectionEngine,
    DetectionScanCountEntry,
    DetectionScanHistory,
    DetectionScanIdentity,
    PreparedDetection,
    _make_prevalidated_scan_identity,
    _radar_snr_const,
)
from stochastic_warfare.detection.estimation import (
    Track,
    TrackCovarianceProvenance,
    TrackState,
    TrackStatus,
    _ucm_bearing_constants,
    _ucm_enu_covariance,
    convert_polar_measurement_to_enu,
    validate_psd_covariance_2x2,
    validate_psd_covariance_4x4,
)
from stochastic_warfare.detection.fog_of_war import (
    ContactRecord,
    ObserverDetectionWitness,
    SideWorldView,
    _current_detection_witnesses_fingerprint,
    _DefensiveTuplePreview,
    _detach_witnesses,
    _update_plan_fingerprint,
)
from stochastic_warfare.detection.identification import ContactInfo, ContactLevel
from stochastic_warfare.detection.intel_fusion import _DeliveryReceiptLedger
from stochastic_warfare.detection.observer_support import (
    ObserverTrackSupportIdentity,
    ObserverTrackSupportState,
    _detach_observer_track_supports,
    _observer_track_supports_fingerprint,
)
from stochastic_warfare.detection.sensor_roles import SensorModeledRole
from stochastic_warfare.detection.sensors import (
    MeasurementModelKind,
    MeasurementModelProvenance,
    MeasurementOperatingEnvelope,
    MeasurementSourceTier,
    PolarRangeBearingMeasurementModel,
    SensorDefinition,
    SensorInstance,
    SensorType,
    signature_domain_for_sensor_type,
)
from stochastic_warfare.detection.signatures import (
    AcousticSignature,
    EMSignature,
    RadarSignature,
    SignatureDomain,
    SignatureProfile,
    ThermalSignature,
    VisualSignature,
)


def _att_id(index: int, *, side: str = "blue", sensor_id: str = "fcr_1") -> TacticalAttachmentIdentity:
    return TacticalAttachmentIdentity(
        reporting_side=side,
        observer_unit_id=f"{side}-obs-{index:04d}",
        source_equipment_index=index % 3,
        sensor_id=sensor_id,
        modeled_role=SensorModeledRole.FIRE_CONTROL_RADAR.value,
    )


def _sample_signature(*, emitting: bool = True) -> SignatureProfile:
    return SignatureProfile(
        profile_id="waveb1-target",
        unit_type="tank",
        visual=VisualSignature(height_m=2.5, cross_section_m2=10.0, contrast=0.7),
        thermal=ThermalSignature(temperature_delta_c=22.0, area_m2=8.0, ir_band_intensity=0.8),
        radar=RadarSignature(base_rcs_m2=15.0),
        acoustic=AcousticSignature(noise_db=72.0, speed_coefficient=2.0),
        electromagnetic=EMSignature(emitting=emitting, power_dbm=45.0 if emitting else 0.0, frequency_ghz=9.5),
    )


def test_estimation_psd_covariance_2x2_and_4x4_fast_path_parity_and_rejection() -> None:
    rng = np.random.default_rng(1337)

    # 2x2 fast path matches NumPy symmetrization across PD and near-symmetric matrices.
    for _ in range(80):
        a = rng.normal(size=(2, 2))
        mat = a @ a.T + np.eye(2) * 0.25
        mat[0, 1] += 1e-13
        expected = 0.5 * (mat + mat.T)
        actual_tuple = validate_psd_covariance_2x2(
            ((float(mat[0, 0]), float(mat[0, 1])), (float(mat[1, 0]), float(mat[1, 1]))),
            label="cov2",
        )
        actual_arr = validate_psd_covariance_2x2(mat, label="cov2_arr")
        np.testing.assert_array_equal(actual_tuple, expected)
        np.testing.assert_array_equal(actual_arr, expected)

    # Rank-deficient singular 2x2 (det == 0) and zero matrix succeed via boundary fallback.
    singular2 = validate_psd_covariance_2x2(((4.0, 2.0), (2.0, 1.0)), label="sing2")
    np.testing.assert_array_equal(singular2, np.array([[4.0, 2.0], [2.0, 1.0]]))
    zero2 = validate_psd_covariance_2x2(((0.0, 0.0), (0.0, 0.0)), label="zero2")
    np.testing.assert_array_equal(zero2, np.zeros((2, 2)))

    # 2x2 invalid matrices fail closed.
    with pytest.raises(ValueError, match="symmetric"):
        validate_psd_covariance_2x2(((4.0, 1.0), (0.0, 4.0)), label="asym2")
    with pytest.raises(ValueError, match="negative diagonal"):
        validate_psd_covariance_2x2(((-1.0, 0.0), (0.0, 1.0)), label="neg2")
    with pytest.raises(ValueError, match="positive semidefinite"):
        validate_psd_covariance_2x2(((1.0, 2.0), (2.0, 1.0)), label="nonpsd2")
    with pytest.raises(ValueError):
        validate_psd_covariance_2x2(((float("nan"), 0.0), (0.0, 1.0)), label="nan2")
    with pytest.raises(ValueError):
        validate_psd_covariance_2x2(((1.0, 0.0, 0.0), (0.0, 1.0, 0.0)), label="shape2")
    # Non-float/bool sequence falls back cleanly to NumPy coercion.
    np.testing.assert_array_equal(
        validate_psd_covariance_2x2(((True, 0.0), (0.0, 1.0)), label="bool2"),  # type: ignore[arg-type]
        np.eye(2, dtype=np.float64),
    )

    # 4x4 Cholesky fast path + singular eigvalsh fallback + rejections.
    for _ in range(60):
        a = rng.normal(size=(4, 4))
        mat = a @ a.T + np.eye(4) * 0.25
        sym_tuple = tuple(tuple(float(v) for v in row) for row in (0.5 * (mat + mat.T)))
        assert validate_psd_covariance_4x4(sym_tuple, label="cov4_sym") == sym_tuple
        mat[1, 3] += 1e-13
        expected = tuple(tuple(float(v) for v in row) for row in mat)
        actual = validate_psd_covariance_4x4(mat, label="cov4")
        assert actual == expected

    sing4 = np.array(
        [
            [4.0, 2.0, 0.0, 0.0],
            [2.0, 1.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    np.testing.assert_array_equal(validate_psd_covariance_4x4(sing4, label="sing4"), sing4)

    bad4 = np.eye(4, dtype=np.float64)
    bad4[0, 3] = bad4[3, 0] = 2.5
    with pytest.raises(ValueError, match="positive semidefinite"):
        validate_psd_covariance_4x4(bad4, label="nonpsd4")
    with pytest.raises(ValueError, match="symmetric"):
        bad_asym = np.eye(4, dtype=np.float64)
        bad_asym[0, 2] = 0.5
        validate_psd_covariance_4x4(bad_asym, label="asym4")


def test_estimation_ucm_polar_conversion_0ulp_parity_and_track_deepcopy() -> None:
    obs = Position(easting=12_345.0, northing=-6_789.0, altitude=150.0)
    envelope = MeasurementOperatingEnvelope(min_range_m=50.0, max_range_m=25_000.0)
    provenance = MeasurementModelProvenance(
        source_tier=MeasurementSourceTier.TIER_1,
        citation="Skolnik 2008",
        model_basis="Polar range/bearing radar specification",
        assumptions="Unbiased converted measurement covariance",
    )
    for bearing_sigma, rho in ((0.1, 0.0), (1.5, 0.25), (12.0, -0.35), (35.0, 0.4)):
        model = PolarRangeBearingMeasurementModel(
            range_sigma_floor_m=25.0,
            range_sigma_fraction=0.015,
            bearing_sigma_deg=bearing_sigma,
            range_bearing_correlation=rho,
            operating_envelope=envelope,
            provenance=provenance,
        )
        # Verify cached bearing constants match direct math bit-for-bit.
        st_rad, emx, cosh_m1, cosh_x, sinh_x, factor = _ucm_bearing_constants(bearing_sigma)
        expected_st = math.radians(bearing_sigma)
        x = expected_st * expected_st
        assert st_rad == expected_st
        assert emx == math.exp(-x)
        assert cosh_m1 == 2.0 * math.sinh(0.5 * x) * math.sinh(0.5 * x)
        assert cosh_x == 1.0 + cosh_m1
        assert sinh_x == math.sinh(x)
        assert factor == 2.0 * emx - 1.0

        for brg in (0.0, 37.25, 90.0, 183.7, 270.0, 359.5):
            slant_r = 8_500.0
            horiz_r = 8_420.0
            converted = convert_polar_measurement_to_enu(
                observer_position=obs,
                slant_range_m=slant_r,
                horizontal_range_m=horiz_r,
                bearing_deg=brg,
                measurement_model=model,
                sensor_id="test_radar",
                effective_min_range_m=50.0,
                effective_max_range_m=25_000.0,
            )
            range_sigma = math.hypot(model.range_sigma_floor_m, model.range_sigma_fraction * slant_r)
            ref_cov = _ucm_enu_covariance(
                horizontal_range_m=horiz_r,
                bearing_rad=math.radians(brg),
                range_sigma_m=range_sigma,
                bearing_sigma_rad=expected_st,
                correlation=rho,
            )
            assert converted.measurement_covariance_m2 == ref_cov

    # Track and TrackCovarianceProvenance fast deepcopy preserves memo and isolates mutation.
    prov = TrackCovarianceProvenance(
        sensor_id="test_radar",
        model_kind=MeasurementModelKind.POLAR_RANGE_BEARING,
        conversion_method=converted.conversion_method,
        source_tier=MeasurementSourceTier.TIER_1,
        citation="Skolnik 2008",
        model_basis="Polar range/bearing radar specification",
        range_sigma_m=30.0,
        bearing_sigma_deg=1.5,
        range_bearing_correlation=0.0,
        measurement_covariance_m2=((25.0, 2.0), (2.0, 16.0)),
        last_prediction_dt_s=5.0,
        process_noise_std_mps2=1.0,
    )
    track = Track(
        track_id="fow-track-01",
        side="blue",
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.5),
        state=TrackState(
            position=np.array([100.0, 200.0], dtype=np.float64),
            velocity=np.array([10.0, -5.0], dtype=np.float64),
            covariance=np.eye(4, dtype=np.float64) * 25.0,
            last_update_time=10.0,
        ),
        status=TrackStatus.CONFIRMED,
        covariance_provenance=prov,
    )
    pair = copy.deepcopy((track, track))
    assert pair[0] is pair[1]
    assert pair[0] is not track
    assert pair[0].state.covariance is not track.state.covariance
    assert pair[0].state.position is not track.state.position
    assert pair[0].covariance_provenance is not prov
    assert pair[0].covariance_provenance == prov
    pair[0].state.covariance[0, 0] = 999.0
    pair[0].state.position[0] = -123.0
    assert track.state.covariance[0, 0] == 25.0
    assert track.state.position[0] == 100.0

    # Subclass with extra attributes falls back cleanly.
    class CustomTrack(Track):
        pass

    ct = CustomTrack(
        track_id="fow-track-02",
        side="blue",
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.5),
        state=TrackState(
            position=np.array([1.0, 2.0], dtype=np.float64),
            velocity=np.array([0.0, 0.0], dtype=np.float64),
            covariance=np.eye(4, dtype=np.float64),
            last_update_time=0.0,
        ),
    )
    ct.extra_tag = ["orig"]  # type: ignore[attr-defined]
    ct_copy = copy.deepcopy(ct)
    assert type(ct_copy) is CustomTrack
    assert ct_copy.extra_tag == ["orig"]  # type: ignore[attr-defined]
    ct_copy.extra_tag.append("mut")  # type: ignore[attr-defined]
    assert ct.extra_tag == ["orig"]  # type: ignore[attr-defined]


def test_indexed_rng_fused_miss_fast_path_exact_transcript_parity_and_tamper() -> None:
    seed = 987_654
    ref_rng = IndexedFOWRNG(seed)
    fast_rng = IndexedFOWRNG(seed)

    ref_alloc = ref_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=5, reporting_sides=("blue", "red"))
    fast_alloc = fast_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=5, reporting_sides=("blue", "red"))

    ref_handles = {"blue": ref_alloc.acquire_side("blue"), "red": ref_alloc.acquire_side("red")}
    fast_handles = {"blue": fast_alloc.acquire_side("blue"), "red": fast_alloc.acquire_side("red")}

    cases = [
        ("blue", f"blue-u-{i // 5:02d}", i % 2, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, f"red-t-{i:03d}", 0.15 if i % 3 else 0.85)
        for i in range(40)
    ] + [
        ("red", f"red-u-{i // 4:02d}", 0, "visual_b", "visual_observation", FOWTargetKind.DECOY if i % 5 == 0 else FOWTargetKind.UNIT, f"blue-t-{i:03d}", 0.25 if i % 2 else 0.9)
        for i in range(30)
    ]

    ref_id_lanes = {"blue": 0, "red": 0}
    for side, obs_id, src_idx, sen_id, role, kind, tgt_id, prob in cases:
        ident = FOWDecisionIdentity(
            engine_tick=5,
            reporting_side=side,
            observer_unit_id=obs_id,
            source_equipment_index=src_idx,
            sensor_id=sen_id,
            modeled_role=role,
            target_kind=kind,
            target_id=tgt_id,
        )
        ref_dec = ref_handles[side].issue(ident)
        ref_u = ref_dec.detection_uniform(probability=prob)
        fast_hit = fast_handles[side]._issue_and_adjudicate_fow_detection(
            obs_id, src_idx, sen_id, role, kind, tgt_id, prob
        )
        if ref_dec.detection_succeeded:
            assert fast_hit is not None
            fast_ident, fast_dec, fast_u = fast_hit
            assert fast_ident == ident
            assert fast_u == ref_u
            if int(tgt_id.rsplit("-", 1)[1]) % 2 == 0:
                ref_cu = ref_dec.identification_uniform(detection_succeeded=True)
                fast_cu = fast_dec.identification_uniform(detection_succeeded=True)
                assert fast_cu == ref_cu
                ref_id_lanes[side] += 1
        else:
            assert fast_hit is None

    for side in ("blue", "red"):
        ref_entries = ref_handles[side].complete()
        fast_total, fast_id_lanes = fast_handles[side]._complete_counts()
        assert fast_total == len(ref_entries)
        assert fast_id_lanes == ref_id_lanes[side]

    ref_record = ref_rng.commit_interval(ref_alloc)
    fast_record = fast_rng.commit_interval(fast_alloc)

    # Bit-exact transcript and record parity.
    assert fast_record.record_bytes == ref_record.record_bytes
    assert fast_record.previous_digest_hex == ref_record.previous_digest_hex
    assert fast_record.transcript_digest_hex == ref_record.transcript_digest_hex
    assert fast_record.committed_entry_count == ref_record.committed_entry_count
    assert fast_record.committed_interval_count == ref_record.committed_interval_count

    # Lazy sequence wrappers materialize exact entries/adjudications and compare equal to tuples.
    assert isinstance(fast_record.entries, _LazyIndexedEntries)
    assert isinstance(fast_record.adjudications, _LazyIndexedAdjudications)
    assert len(fast_record.entries) == len(ref_record.entries)
    assert fast_record.entries == ref_record.entries
    assert fast_record.adjudications == ref_record.adjudications
    assert fast_record.entries[0] == ref_record.entries[0]
    assert fast_record.entries[-1] == ref_record.entries[-1]
    assert fast_record.entries[2:5] == ref_record.entries[2:5]
    assert fast_record.adjudications[2:5] == ref_record.adjudications[2:5]

    # _ReusablePhilox full state matches fresh np.random.Philox after unchecked draw.
    philox = _ReusablePhilox(ref_rng.key)
    counter = ref_record.entries[0].counter
    lanes = philox._draw_block_unchecked(counter)
    fresh = np.random.Philox(counter=int.from_bytes(counter, "big"), key=int.from_bytes(ref_rng.key, "big"))
    assert lanes == tuple(int(v) for v in fresh.random_raw(4))
    assert philox.get_state()["buffer_pos"] == fresh.state["buffer_pos"]
    np.testing.assert_array_equal(philox.get_state()["state"]["counter"], fresh.state["state"]["counter"])

    # Fail-closed duplicate detection on same-side fused path.
    dup_alloc = fast_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=6, reporting_sides=("blue",))
    dup_handle = dup_alloc.acquire_side("blue")
    dup_handle._issue_and_adjudicate_fow_detection(
        "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
    )
    with pytest.raises(IndexedRNGLifecycleError, match="more than once"):
        dup_handle._issue_and_adjudicate_fow_detection(
            "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
        )

    # Non-canonical str subclass fails closed with IndexedRNGValidationError.
    class _SubStr(str):
        pass

    bad_rng = IndexedFOWRNG(seed)
    bad_alloc = bad_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
    bad_handle = bad_alloc.acquire_side("blue")
    with pytest.raises(IndexedRNGValidationError):
        bad_handle._issue_and_adjudicate_fow_detection(
            "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, _SubStr("red-t-000"), 0.5
        )

    # Tampered missed-detection probability disagrees with lane zero and fails closed at commit.
    tamper_rng = IndexedFOWRNG(seed)
    t_alloc = tamper_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
    t_handle = t_alloc.acquire_side("blue")
    assert (
        t_handle._issue_and_adjudicate_fow_detection(
            "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
        )
        is None
    )
    t_handle._complete_counts()
    row = t_handle._missed_detections[0]
    t_handle._missed_detections[0] = (row[0], row[1], row[2], row[3], row[4], 1.0, row[6])
    with pytest.raises(IndexedRNGLifecycleError, match="disagrees with lane zero"):
        tamper_rng.prepare_interval_commit(t_alloc)


def test_cadence_zipped_fingerprint_and_fast_staging_parity_and_tamper() -> None:
    scheduler = TacticalCadenceScheduler()
    ids = [_att_id(i, side="blue" if i < 6 else "red") for i in range(12)]
    roster0 = [
        TacticalCadenceAttachment(
            identity=ident,
            native_period=3 if idx % 3 == 0 else 1,
            lod_period=2 if idx % 4 == 0 else 1,
            operational=True,
        )
        for idx, ident in enumerate(ids)
    ]
    plan0 = scheduler.stage_interval(roster0)
    plan0 = scheduler.stage_observation_readiness(
        plan0,
        native_ready_attachments=(ids[0],),
        lod_ready_attachments=(ids[4],),
    )
    assert plan0.state_for(ids[0]).native_pending_ready is True
    assert plan0.state_for(ids[4]).lod_pending_ready is True
    commit0 = scheduler.prepare_interval_commit(plan0)
    scheduler.commit_prepared_interval(commit0)

    # Next interval drops one attachment (so len(phase_assignments) > len(decisions))
    # and defers native_period=3 attachments (non-None deferral fields) + witness promotion.
    roster1 = [
        TacticalCadenceAttachment(
            identity=ident,
            native_period=3 if idx % 3 == 0 else 1,
            lod_period=2 if idx % 4 == 0 else 1,
            operational=True,
        )
        for idx, ident in enumerate(ids[:-1])
    ]
    plan1 = scheduler.stage_interval(roster1)
    assert len(plan1.phase_assignments) == len(plan1.decisions) + 1
    plan1 = scheduler.stage_witness_promotions(plan1, (ids[0].observer,))

    # Detached graph isolates identities/states/assignments while preserving equality.
    d_states, d_assigns = _detached_cadence_state_graph(
        states=plan1.staged_states,
        phase_assignments=plan1.phase_assignments,
    )
    assert len(d_states) == len(plan1.staged_states)
    assert len(d_assigns) == len(plan1.phase_assignments)
    first_st = plan1.staged_states[0]
    assert d_states[first_st.identity] == first_st
    assert d_states[first_st.identity] is not first_st
    assert d_states[first_st.identity].identity is not first_st.identity

    # Fingerprint detects tampering across every zipped section and restores cleanly.
    fp_base = _interval_plan_fingerprint(plan1)

    object.__setattr__(plan1.decisions[0], "operational", 1)
    assert _interval_plan_fingerprint(plan1) != fp_base
    object.__setattr__(plan1.decisions[0], "operational", True)
    assert _interval_plan_fingerprint(plan1) == fp_base

    orig_ndue = plan1.staged_states[0].native_next_due
    object.__setattr__(plan1.staged_states[0], "native_next_due", orig_ndue + 1)
    assert _interval_plan_fingerprint(plan1) != fp_base
    object.__setattr__(plan1.staged_states[0], "native_next_due", orig_ndue)
    assert _interval_plan_fingerprint(plan1) == fp_base

    orig_res = plan1.phase_assignments[0].native_phase_residue
    object.__setattr__(plan1.phase_assignments[0], "native_phase_residue", orig_res + 1)
    assert _interval_plan_fingerprint(plan1) != fp_base
    object.__setattr__(plan1.phase_assignments[0], "native_phase_residue", orig_res)
    assert _interval_plan_fingerprint(plan1) == fp_base

    orig_obs = plan1.witness_promoted_observers[0].observer_unit_id
    object.__setattr__(plan1.witness_promoted_observers[0], "observer_unit_id", "tampered-obs")
    assert _interval_plan_fingerprint(plan1) != fp_base
    object.__setattr__(plan1.witness_promoted_observers[0], "observer_unit_id", orig_obs)
    assert _interval_plan_fingerprint(plan1) == fp_base

    scheduler.abort_interval(plan1)

    # Observer identity validation still rejects untrimmed/empty strings after cache warmup.
    valid_obs = TacticalObserverIdentity(reporting_side="blue", observer_unit_id="blue-obs-0000")
    assert valid_obs.reporting_side == "blue"
    with pytest.raises(ValueError):
        TacticalObserverIdentity(reporting_side=" blue ", observer_unit_id="blue-obs-0000")
    with pytest.raises(ValueError):
        TacticalObserverIdentity(reporting_side="blue", observer_unit_id="")


def test_observer_support_projected_within_limits_and_detachment_parity() -> None:
    rng = np.random.default_rng(4242)
    for idx in range(50):
        a = rng.normal(size=(2, 2))
        cov_pos = a @ a.T + np.eye(2) * float(rng.uniform(4.0, 400.0))
        cov = (
            (float(cov_pos[0, 0]), float(cov_pos[0, 1]), 0.0, 0.0),
            (float(cov_pos[1, 0]), float(cov_pos[1, 1]), 0.0, 0.0),
            (0.0, 0.0, 100.0, 0.0),
            (0.0, 0.0, 0.0, 100.0),
        )
        state = ObserverTrackSupportState(
            identity=ObserverTrackSupportIdentity(
                attachment_identity=_att_id(idx),
                target_id=f"red-t-{idx:03d}",
            ),
            fusion_track_id=f"fow-track-{idx:03d}",
            sensor_type=SensorType.RADAR,
            observation_ordinal=0,
            observation_time_s=10.0,
            native_period=3,
            native_phase_residue=0,
            native_due_ordinal=3,
            position_m=(float(rng.uniform(-5000, 5000)), float(rng.uniform(-5000, 5000))),
            velocity_mps=(float(rng.uniform(-20, 20)), float(rng.uniform(-20, 20))),
            covariance=cov,
        )
        dt = float(rng.choice([0.0, 1.0, 5.0, 20.0]))
        pnoise = float(rng.uniform(0.5, 4.0))
        obs_e = float(rng.uniform(-5000, 5000))
        obs_n = float(rng.uniform(-5000, 5000))
        reach = float(rng.uniform(1000, 12000))
        max_unc = float(rng.uniform(5.0, 250.0))

        projected = state.project(
            projection_ordinal=1,
            projection_time_s=10.0 + dt,
            process_noise_std_mps2=pnoise,
        )
        # project() must detach identity and attachment_identity from the live state.
        assert projected.identity == state.identity
        assert projected.identity is not state.identity
        assert projected.identity.attachment_identity is not state.identity.attachment_identity

        ref_within = projected.is_within_limits(
            observer_easting_m=obs_e,
            observer_northing_m=obs_n,
            reach_m=reach,
            max_position_uncertainty_m=max_unc,
        )
        fast_within = state._projected_within_limits(
            projection_ordinal=1,
            projection_time_s=10.0 + dt,
            process_noise_std_mps2=pnoise,
            observer_easting_m=obs_e,
            observer_northing_m=obs_n,
            reach_m=reach,
            max_position_uncertainty_m=max_unc,
        )
        assert fast_within is ref_within

    # Null-byte delimiter collision resistance in _observer_track_supports_fingerprint.
    s1 = ObserverTrackSupportState(
        identity=ObserverTrackSupportIdentity(attachment_identity=_att_id(1), target_id="a"),
        fusion_track_id="b",
        sensor_type=SensorType.RADAR,
        observation_ordinal=0,
        observation_time_s=0.0,
        native_period=2,
        native_phase_residue=0,
        native_due_ordinal=2,
        position_m=(1.0, 2.0),
        velocity_mps=(0.0, 0.0),
        covariance=(
            (1.0, 0.0, 0.0, 0.0),
            (0.0, 1.0, 0.0, 0.0),
            (0.0, 0.0, 1.0, 0.0),
            (0.0, 0.0, 0.0, 1.0),
        ),
    )
    s2 = copy.deepcopy(s1)
    object.__setattr__(s1.identity, "target_id", "a\x00b")
    object.__setattr__(s1, "fusion_track_id", "c")
    object.__setattr__(s2.identity, "target_id", "a")
    object.__setattr__(s2, "fusion_track_id", "b\x00c")
    assert _observer_track_supports_fingerprint((s1,)) != _observer_track_supports_fingerprint((s2,))

    # _detach_observer_track_supports preserves memo for duplicate entries.
    detached = _detach_observer_track_supports((s1, s1))
    assert detached[0] is detached[1]
    assert detached[0] is not s1


def test_detection_fast_post_fov_and_scan_history_digest_parity_and_tamper() -> None:
    obs_pos = Position(easting=0.0, northing=0.0, altitude=0.0)
    tgt_pos = Position(easting=4500.0, northing=3200.0, altitude=0.0)
    dx = tgt_pos.easting - obs_pos.easting
    dy = tgt_pos.northing - obs_pos.northing
    rng_m = math.sqrt(dx * dx + dy * dy)
    sig = _sample_signature(emitting=True)
    quiet_sig = _sample_signature(emitting=False)
    si = _make_prevalidated_scan_identity("blue", "blue-u-01", 0)
    assert si == DetectionScanIdentity(side="blue", observer_unit_id="blue-u-01", source_equipment_index=0)

    sensor_defs = [
        SensorDefinition(
            sensor_id="radar_fcr",
            sensor_type="RADAR",
            display_name="Radar",
            max_range_m=30_000.0,
            detection_threshold=8.0,
            peak_power_w=50_000.0,
            antenna_gain_dbi=32.0,
            frequency_mhz=9500.0,
            requires_los=False,
        ),
        SensorDefinition(
            sensor_id="opt_vis",
            sensor_type="VISUAL",
            display_name="Visual",
            max_range_m=15_000.0,
            detection_threshold=5.0,
            requires_los=False,
        ),
        SensorDefinition(
            sensor_id="flir_th",
            sensor_type="THERMAL",
            display_name="Thermal",
            max_range_m=15_000.0,
            detection_threshold=5.0,
            requires_los=False,
        ),
        SensorDefinition(
            sensor_id="esm_rx",
            sensor_type="ESM",
            display_name="ESM",
            max_range_m=50_000.0,
            detection_threshold=5.0,
            requires_los=False,
        ),
        SensorDefinition(
            sensor_id="ac_rx",
            sensor_type="PASSIVE_ACOUSTIC",
            display_name="Acoustic",
            max_range_m=10_000.0,
            detection_threshold=5.0,
            requires_los=False,
        ),
    ]

    for defn in sensor_defs:
        sensor = SensorInstance(defn)
        s_type = sensor.sensor_type
        sig_dom = signature_domain_for_sensor_type(s_type)
        radar_const = (
            _radar_snr_const(defn.peak_power_w or 1000.0, defn.antenna_gain_dbi or 0.0, defn.frequency_mhz or 3000.0)
            if sig_dom is SignatureDomain.RADAR
            else None
        )
        eng_ref = DetectionEngine(DetectionConfig(enable_integration_gain=True), rng=np.random.default_rng(7))
        eng_fast = DetectionEngine(DetectionConfig(enable_integration_gain=True), rng=np.random.default_rng(7))
        # Prime verified strings so both cold and warm paths run.
        for scan_iter in range(3):
            cur_sig = quiet_sig if (s_type is SensorType.ESM and scan_iter == 2) else sig
            ref = eng_ref._prepare_fow_detection_post_fov(
                obs_pos,
                tgt_pos,
                sensor,
                cur_sig,
                sensor_type=s_type,
                signature_domain=sig_dom,
                range_m=rng_m,
                dx=dx,
                dy=dy,
                bearing_deg=None,
                horizontal_range_m=rng_m,
                target_id="red-t-01",
                scan_identity=si,
                jam_snr_penalty_db=1.5 if scan_iter == 1 else 0.0,
            )
            fast = eng_fast._prepare_fow_detection_post_fov_fast(
                obs_pos,
                tgt_pos,
                sensor,
                defn,
                cur_sig,
                s_type,
                sig_dom,
                radar_const,
                rng_m,
                dx,
                dy,
                None,
                rng_m,
                None,
                1.8,
                0.0,
                0.0,
                0,
                100.0,
                10000.0,
                1.0,
                70.0,
                0.01,
                None,
                "red-t-01",
                si,
                1.5 if scan_iter == 1 else 0.0,
                True,
                True,
            )
            if isinstance(ref, DetectionDecisionStage):
                assert fast is ref
            else:
                assert isinstance(ref, PreparedDetection)
                assert type(fast) is tuple
                f_pd, f_snr, f_hrng, f_brg = fast
                assert f_pd == ref.probability
                assert f_snr == ref.snr_db
                assert f_hrng == ref.horizontal_range_m
                assert f_brg == ref.bearing_deg

    # PreparedDetection.adjudicate fast path & invalid rejection.
    prep = PreparedDetection(
        probability=0.6,
        snr_db=10.0,
        range_m=5000.0,
        horizontal_range_m=5000.0,
        sensor_type=SensorType.RADAR,
        bearing_deg=45.0,
    )
    assert prep.adjudicate(0.25).detected is True
    assert prep.adjudicate(0.75).detected is False
    with pytest.raises(ValueError):
        prep.adjudicate(1.0)
    with pytest.raises(ValueError):
        prep.adjudicate(float("nan"))
    with pytest.raises(ValueError):
        prep.adjudicate(True)  # type: ignore[arg-type]

    # Scan history JSON fingerprint + binary _entries_live_digest parity and tamper sensitivity.
    hist = DetectionScanHistory()
    raw_counts = {
        ("blue", "u-01", 0, "radar", f"t-{i:02d}"): (i % 7) + 1
        for i in range(14)
    }
    raw_counts[("red", "u-ü", 1, "vis", 't-"quote')] = 3
    snap = hist._stage_fow_values(raw_counts)
    ref_json_fp = hashlib.sha256(
        json.dumps(
            [
                {
                    "scan_identity": {
                        "side": e.scan_identity.side,
                        "observer_unit_id": e.scan_identity.observer_unit_id,
                        "source_equipment_index": e.scan_identity.source_equipment_index,
                    },
                    "sensor_id": e.sensor_id,
                    "target_id": e.target_id,
                    "count": e.count,
                }
                for e in snap.entries
                if e.scan_identity is not None
            ],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert snap._fingerprint == ref_json_fp
    assert DetectionScanHistory.fingerprint(snap.entries) == ref_json_fp

    live_fp = DetectionScanHistory._entries_live_digest(snap.entries)
    e0 = copy.deepcopy(snap.entries[0])
    object.__setattr__(e0, "count", True)
    assert DetectionScanHistory._entries_live_digest((e0,) + snap.entries[1:]) != live_fp
    e1 = copy.deepcopy(snap.entries[0])
    object.__setattr__(e1, "count", e1.count + 1)
    assert DetectionScanHistory._entries_live_digest((e1,) + snap.entries[1:]) != live_fp
    e2 = copy.deepcopy(snap.entries[0])
    assert e2.scan_identity is not None
    object.__setattr__(e2.scan_identity, "side", "tampered")
    assert DetectionScanHistory._entries_live_digest((e2,) + snap.entries[1:]) != live_fp

    # _make_prevalidated_scan_identity rejects invalid fields cleanly.
    with pytest.raises(ValueError):
        _make_prevalidated_scan_identity("", "obs", 0)
    with pytest.raises(ValueError):
        _make_prevalidated_scan_identity("blue", "obs", -1)


def test_fog_of_war_defensive_tuple_preview_witness_digest_and_sensor_domains() -> None:
    # _DefensiveTuplePreview lazy materialization, retirement, and weakref GC release.
    class _WorkspaceStub:
        def __init__(self) -> None:
            self.data = ("a", "b", "c")

    calls = 0

    def _build_preview() -> tuple[_DefensiveTuplePreview, weakref.ReferenceType[_WorkspaceStub]]:
        workspace = _WorkspaceStub()

        def _snapshot() -> tuple[str, ...]:
            nonlocal calls
            calls += 1
            return tuple(workspace.data)

        return _DefensiveTuplePreview(_snapshot), weakref.ref(workspace)

    preview, ws_ref = _build_preview()
    assert calls == 0
    assert preview[0] == "a"
    assert calls == 1
    assert list(preview) == ["a", "b", "c"]
    assert calls == 1  # cached after first read
    preview.retire()
    gc.collect()
    assert ws_ref() is None
    assert preview[1] == "b"  # still readable after retirement once materialized

    ws2 = _WorkspaceStub()
    preview_unread = _DefensiveTuplePreview(lambda: tuple(ws2.data))
    preview_unread.retire()
    with pytest.raises(RuntimeError, match="stale"):
        _ = len(preview_unread)

    # Witness detachment memo preservation & fingerprint tamper sensitivity.
    w1 = ObserverDetectionWitness(
        side="blue",
        observer_unit_id="blue-01",
        target_id="red-01",
        source_equipment_index=0,
        sensor_id="radar_1",
        modeled_role="fire_control_radar",
        logical_time_s=15.0,
        detected=True,
        probability=0.75,
        snr_db=14.2,
        range_m=5200.0,
        sensor_type="RADAR",
        bearing_deg=123.4,
    )
    detached = _detach_witnesses((w1, w1))
    assert detached[0] is detached[1]
    assert detached[0] is not w1
    assert detached[0] == w1

    w_fp = _current_detection_witnesses_fingerprint({"blue": (detached[0],)})
    object.__setattr__(detached[0], "probability", math.nextafter(0.75, math.inf))
    assert _current_detection_witnesses_fingerprint({"blue": (detached[0],)}) != w_fp
    object.__setattr__(detached[0], "probability", 0.75)
    assert _current_detection_witnesses_fingerprint({"blue": (detached[0],)}) == w_fp
    object.__setattr__(detached[0], "detected", 1)
    assert _current_detection_witnesses_fingerprint({"blue": (detached[0],)}) != w_fp
    object.__setattr__(detached[0], "detected", True)
    object.__setattr__(detached[0], "snr_db", float("nan"))
    with pytest.raises(ValueError):
        _current_detection_witnesses_fingerprint({"blue": (detached[0],)})

    # ContactRecord and SideWorldView custom __deepcopy__ preserves memo and isolates mutation.
    track = Track(
        track_id="t-1",
        side="blue",
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.3),
        state=TrackState(
            position=np.array([10.0, 20.0], dtype=np.float64),
            velocity=np.array([1.0, 2.0], dtype=np.float64),
            covariance=np.eye(4, dtype=np.float64),
            last_update_time=5.0,
        ),
    )
    rec = ContactRecord(
        contact_id="red-01",
        track=track,
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.3),
        first_detected_time=5.0,
        last_sensor_contact_time=5.0,
        reporting_sensors=["radar_1"],
    )
    wv = SideWorldView(side="blue", contacts={"red-01": rec}, last_update_time=5.0)
    wv_pair = copy.deepcopy((wv, wv))
    assert wv_pair[0] is wv_pair[1]
    assert wv_pair[0] is not wv
    assert wv_pair[0].contacts["red-01"] is not rec
    assert wv_pair[0].contacts["red-01"].track is not track
    wv_pair[0].contacts["red-01"].reporting_sensors.append("mutated")
    assert rec.reporting_sensors == ["radar_1"]

    # signature_domain_for_sensor_type fast dict exact parity and invalid rejection.
    assert signature_domain_for_sensor_type(SensorType.RADAR) is SignatureDomain.RADAR
    assert signature_domain_for_sensor_type(SensorType.VISUAL) is SignatureDomain.VISUAL
    assert signature_domain_for_sensor_type(SensorType.THERMAL) is SignatureDomain.THERMAL
    assert signature_domain_for_sensor_type(SensorType.ESM) is SignatureDomain.ELECTROMAGNETIC
    assert signature_domain_for_sensor_type(SensorType.PASSIVE_SONAR) is SignatureDomain.ACOUSTIC
    with pytest.raises((TypeError, ValueError)):
        signature_domain_for_sensor_type("RADAR")  # type: ignore[arg-type]
    with pytest.raises((TypeError, ValueError)):
        signature_domain_for_sensor_type(Domain.GROUND)  # type: ignore[arg-type]


def test_waveb1_verifier_audit_fail_closed_regressions() -> None:
    """Direct regression checks for all 7 verifier audit findings."""
    # 1 & 2. IndexedFOWRNG missed-row fallback unpack/poisoning + lazy record hashability.
    seed = 202604
    ref_rng = IndexedFOWRNG(seed)
    fast_rng = IndexedFOWRNG(seed)
    ra = ref_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
    fa = fast_rng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
    rh = ra.acquire_side("blue")
    fh = fa.acquire_side("blue")
    ident = FOWDecisionIdentity(
        engine_tick=0,
        reporting_side="blue",
        observer_unit_id="blue-u-00",
        source_equipment_index=0,
        sensor_id="radar_a",
        modeled_role="fire_control_radar",
        target_kind=FOWTargetKind.UNIT,
        target_id="red-t-000",
    )
    rd = rh.issue(ident)
    rd.detection_uniform(probability=0.0)
    rh.complete()
    assert fh._issue_and_adjudicate_fow_detection(
        "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
    ) is None
    fh._complete_counts()
    ref_rec = ref_rng.commit_interval(ra)
    fast_rec = fast_rng.commit_interval(fa)
    assert hash(fast_rec) == hash(ref_rec)
    assert hash(fast_rec.entries) == hash(ref_rec.entries)
    assert hash(fast_rec.adjudications) == hash(ref_rec.adjudications)

    for field_idx, bad_val in ((1, "red"), (4, 99), (6, True)):
        trng = IndexedFOWRNG(seed)
        ta = trng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
        th = ta.acquire_side("blue")
        assert th._issue_and_adjudicate_fow_detection(
            "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
        ) is None
        th._complete_counts()
        row = list(th._missed_detections[0])
        row[field_idx] = bad_val
        th._missed_detections[0] = tuple(row)  # type: ignore[assignment]
        with pytest.raises(IndexedRNGLifecycleError):
            trng.prepare_interval_commit(ta)
        assert trng._poisoned is True
        assert ta._state == "poisoned"

    # Also reject malformed missed-row tuple shape and invalid counter/lanes fail-closed.
    for bad_row in (
        (b"short",),
        (b"short", "blue", b"pre", (0, 0, 0, 0), 1, 0.0, False),
        (b"\x00" * 32, "blue", b"pre", (0, "bad", 0, 0), 1, 0.0, False),
    ):
        trng = IndexedFOWRNG(seed)
        ta = trng.begin_interval(module=ModuleId.DETECTION, engine_tick=0, reporting_sides=("blue",))
        th = ta.acquire_side("blue")
        assert th._issue_and_adjudicate_fow_detection(
            "blue-u-00", 0, "radar_a", "fire_control_radar", FOWTargetKind.UNIT, "red-t-000", 0.0
        ) is None
        th._complete_counts()
        th._missed_detections[0] = bad_row  # type: ignore[assignment]
        with pytest.raises((IndexedRNGLifecycleError, IndexedRNGValidationError)):
            trng.prepare_interval_commit(ta)
        assert trng._poisoned is True
        assert ta._state == "poisoned"

    # 3. Cadence _detached_cadence_state_graph and stage_interval reject tampered invariants.
    sched = TacticalCadenceScheduler()
    att_id = _att_id(0, side="blue")
    att = TacticalCadenceAttachment(identity=att_id, native_period=3, lod_period=1, operational=True)
    plan = sched.stage_interval((att,))
    for tamper_attr, tamper_val in (
        ("native_phase_residue", 2),
        ("native_deferrals", -5),
        ("lod_pending_deferral_period", 2),
    ):
        bad_state = copy.deepcopy(plan.staged_states[0])
        object.__setattr__(bad_state, tamper_attr, tamper_val)
        with pytest.raises(ValueError):
            _detached_cadence_state_graph(states=(bad_state,), phase_assignments=plan.phase_assignments)

    bad_ident_state = copy.deepcopy(plan.staged_states[0])
    object.__setattr__(bad_ident_state.identity, "reporting_side", "   ")
    with pytest.raises(ValueError):
        _detached_cadence_state_graph(states=(bad_ident_state,), phase_assignments=plan.phase_assignments)

    bad_assign = copy.deepcopy(plan.phase_assignments[0])
    object.__setattr__(bad_assign, "native_phase_residue", 2)
    with pytest.raises(ValueError):
        _detached_cadence_state_graph(states=plan.staged_states, phase_assignments=(bad_assign,))
    sched.abort_interval(plan)

    bad_req = TacticalCadenceAttachment(identity=_att_id(1, side="blue"), native_period=2, lod_period=1, operational=True)
    object.__setattr__(bad_req.identity, "reporting_side", "   ")
    with pytest.raises(ValueError):
        TacticalCadenceScheduler().stage_interval((bad_req,))

    # 4. ObserverTrackSupportState.project() and _projected_within_limits() reject tampered strings/fields.
    sup = ObserverTrackSupportState(
        identity=ObserverTrackSupportIdentity(attachment_identity=_att_id(2), target_id="red-t-01"),
        fusion_track_id="fow-track-01",
        sensor_type=SensorType.RADAR,
        observation_ordinal=0,
        observation_time_s=5.0,
        native_period=3,
        native_phase_residue=0,
        native_due_ordinal=3,
        position_m=(1000.0, 1000.0),
        velocity_mps=(0.0, 0.0),
        covariance=(
            (16.0, 0.0, 0.0, 0.0),
            (0.0, 16.0, 0.0, 0.0),
            (0.0, 0.0, 25.0, 0.0),
            (0.0, 0.0, 0.0, 25.0),
        ),
    )
    for bad_ftid in ("   ", ""):
        tampered_sup = copy.deepcopy(sup)
        object.__setattr__(tampered_sup, "fusion_track_id", bad_ftid)
        with pytest.raises(ValueError):
            tampered_sup.project(projection_ordinal=1, projection_time_s=10.0, process_noise_std_mps2=1.0)
        with pytest.raises(ValueError):
            tampered_sup._projected_within_limits(
                projection_ordinal=1,
                projection_time_s=10.0,
                process_noise_std_mps2=1.0,
                observer_easting_m=0.0,
                observer_northing_m=0.0,
                reach_m=10_000.0,
                max_position_uncertainty_m=500.0,
            )
    tampered_att_sup = copy.deepcopy(sup)
    object.__setattr__(tampered_att_sup.identity.attachment_identity, "sensor_id", "   ")
    with pytest.raises(ValueError):
        tampered_att_sup.project(projection_ordinal=1, projection_time_s=10.0, process_noise_std_mps2=1.0)
    with pytest.raises(ValueError):
        tampered_att_sup._projected_within_limits(
            projection_ordinal=1,
            projection_time_s=10.0,
            process_noise_std_mps2=1.0,
            observer_easting_m=0.0,
            observer_northing_m=0.0,
            reach_m=10_000.0,
            max_position_uncertainty_m=500.0,
        )

    # 5. TrackCovarianceProvenance int->float normalization, 2x2 overflow rejection, object-dtype Track deepcopy.
    prov_norm = TrackCovarianceProvenance(
        sensor_id="radar_1",
        model_kind=MeasurementModelKind.POLAR_RANGE_BEARING,
        conversion_method="ucm_polar_to_enu",
        source_tier=MeasurementSourceTier.TIER_1,
        citation="Skolnik 2008",
        model_basis="Polar range/bearing radar specification",
        range_sigma_m=10.0,
        bearing_sigma_deg=1.0,
        range_bearing_correlation=0.0,
        measurement_covariance_m2=((1, 0), (0, 1)),  # type: ignore[arg-type]
        last_prediction_dt_s=0.0,
        process_noise_std_mps2=1.0,
    )
    assert all(type(v) is float for row in prov_norm.measurement_covariance_m2 for v in row)
    with pytest.raises(ValueError, match="positive semidefinite"):
        validate_psd_covariance_2x2(((1e200, 2e200), (2e200, 1e200)), label="overflow_nonpsd")
    obj_arr = np.empty(2, dtype=object)
    obj_arr[0] = ["inner"]
    obj_arr[1] = ["b"]
    obj_track = Track(
        track_id="t-obj",
        side="blue",
        contact_info=ContactInfo(ContactLevel.DETECTED, None, None, None, 0.3),
        state=TrackState(
            position=obj_arr,
            velocity=np.array([0.0, 0.0], dtype=np.float64),
            covariance=np.eye(4, dtype=np.float64),
            last_update_time=0.0,
        ),
    )
    obj_track_copy = copy.deepcopy(obj_track)
    obj_track_copy.state.position[0].append("mutated")
    assert obj_track.state.position[0] == ["inner"]

    # 6. _entries_live_digest is pointer-identity independent & _make_prevalidated_scan_identity rejects untrimmed.
    si_shared = DetectionScanIdentity(side="blue", observer_unit_id="u-1", source_equipment_index=0)
    si_dup1 = DetectionScanIdentity(side="blue", observer_unit_id="u-1", source_equipment_index=0)
    si_dup2 = DetectionScanIdentity(side="blue", observer_unit_id="u-1", source_equipment_index=0)
    assert si_dup1 is not si_dup2 and si_dup1 == si_dup2
    entries_shared = (
        DetectionScanCountEntry(scan_identity=si_shared, sensor_id="r1", target_id="t1", count=1),
        DetectionScanCountEntry(scan_identity=si_shared, sensor_id="r1", target_id="t2", count=2),
    )
    entries_distinct = (
        DetectionScanCountEntry(scan_identity=si_dup1, sensor_id="r1", target_id="t1", count=1),
        DetectionScanCountEntry(scan_identity=si_dup2, sensor_id="r1", target_id="t2", count=2),
    )
    assert DetectionScanHistory._entries_live_digest(entries_shared) == DetectionScanHistory._entries_live_digest(
        entries_distinct
    )
    with pytest.raises(ValueError):
        _make_prevalidated_scan_identity(" blue ", "u-1", 0)
    with pytest.raises(ValueError):
        _make_prevalidated_scan_identity("blue", " u-1 ", 0)

    # 7. _update_plan_fingerprint rejects/distinguishes tampered non-canonical empty fusion containers.
    base_fusion = {
        "tracks": {"blue": {}},
        "track_counter": 0,
        "fow_track_counters": {"blue": 0},
        "rng_state": {"bit_generator": "PCG64"},
        "satellite_passes": {"blue": []},
        "delivery_receipts": [],
        "delivery_receipt_ledger": _DeliveryReceiptLedger([], revision=1),
        "imint_target_tracks": {"blue": {}},
    }
    base_kwargs = {
        "reporting_sides": ("blue",),
        "world_views": {"blue": SideWorldView(side="blue", contacts={}, last_update_time=0.0)},
        "current_detection_witnesses": {"blue": ()},
        "observer_track_supports": (),
        "rng_state": {"bit_generator": "PCG64"},
        "intel_fusion": base_fusion,
        "scan_counts": None,
        "receipts": (),
    }
    base_fp = _update_plan_fingerprint(**base_kwargs)
    ledger_fusion = dict(base_fusion, delivery_receipts=base_fusion["delivery_receipt_ledger"])
    assert _update_plan_fingerprint(**dict(base_kwargs, intel_fusion=ledger_fusion)) == base_fp
    for bad_key, bad_val in (
        ("satellite_passes", {"blue": None}),
        ("satellite_passes", {"blue": 0}),
        ("imint_target_tracks", {"blue": []}),
        ("delivery_receipts", None),
        ("delivery_receipts", ()),
    ):
        tampered_fusion = dict(base_fusion)
        tampered_fusion[bad_key] = bad_val
        tampered_kwargs = dict(base_kwargs, intel_fusion=tampered_fusion)
        try:
            tampered_fp = _update_plan_fingerprint(**tampered_kwargs)
        except (AttributeError, TypeError, ValueError):
            continue
        assert tampered_fp != base_fp
