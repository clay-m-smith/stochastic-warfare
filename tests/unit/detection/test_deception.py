"""Tests for detection/deception.py — decoys, camouflage, feints."""

from __future__ import annotations

import copy

import numpy as np
import pytest

from stochastic_warfare.core.types import Position
from stochastic_warfare.detection.deception import (
    Decoy,
    DeceptionEngine,
    DeceptionType,
)
from stochastic_warfare.detection.signatures import (
    AcousticSignature,
    EMSignature,
    RadarSignature,
    SignatureProfile,
    ThermalSignature,
    VisualSignature,
)


# ── helpers ──────────────────────────────────────────────────────────


def _engine(seed: int = 42) -> DeceptionEngine:
    return DeceptionEngine(rng=np.random.Generator(np.random.PCG64(seed)))


# ── DeceptionType enum ────────────────────────────────────────────────


class TestDeceptionType:
    def test_values(self) -> None:
        assert DeceptionType.DECOY_VISUAL == 0
        assert DeceptionType.DECOY_THERMAL == 1
        assert DeceptionType.DECOY_RADAR == 2
        assert DeceptionType.DECOY_ACOUSTIC == 3
        assert DeceptionType.FEINT == 4
        assert DeceptionType.FALSE_EMISSIONS == 5
        assert DeceptionType.CAMOUFLAGE == 6


# ── Decoy deployment ─────────────────────────────────────────────────


class TestDeployDecoy:
    def test_basic(self) -> None:
        engine = _engine()
        decoy = engine.deploy_decoy(Position(1000.0, 2000.0, 0.0), DeceptionType.DECOY_RADAR)
        assert decoy.active is True
        assert decoy.effectiveness == 1.0
        assert decoy.decoy_id.startswith("decoy-")

    def test_custom_signature(self) -> None:
        engine = _engine()
        sig = SignatureProfile(
            profile_id="custom", unit_type="decoy",
            visual=VisualSignature(cross_section_m2=20.0),
        )
        decoy = engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.DECOY_VISUAL, signature=sig)
        assert decoy.signature.visual.cross_section_m2 == 20.0

    def test_multiple_decoys(self) -> None:
        engine = _engine()
        d1 = engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR)
        d2 = engine.deploy_decoy(Position(1000.0, 0.0, 0.0), DeceptionType.DECOY_THERMAL)
        assert d1.decoy_id != d2.decoy_id
        assert len(engine.active_decoys()) == 2


# ── Decoy degradation ────────────────────────────────────────────────


class TestUpdateDecoys:
    def test_effectiveness_degrades(self) -> None:
        engine = _engine()
        decoy = engine.deploy_decoy(
            Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR,
            degradation_rate=0.1,
        )
        engine.update_decoys(dt=5.0)
        assert decoy.effectiveness == pytest.approx(0.5)

    def test_deactivates_at_zero(self) -> None:
        engine = _engine()
        decoy = engine.deploy_decoy(
            Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR,
            degradation_rate=0.1,
        )
        engine.update_decoys(dt=20.0)
        assert decoy.effectiveness == 0.0
        assert decoy.active is False

    def test_inactive_not_updated(self) -> None:
        engine = _engine()
        decoy = engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR)
        decoy.active = False
        decoy.effectiveness = 0.5
        engine.update_decoys(dt=10.0)
        assert decoy.effectiveness == 0.5  # unchanged

    def test_active_decoys_filter(self) -> None:
        engine = _engine()
        d1 = engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR)
        d2 = engine.deploy_decoy(Position(1000.0, 0.0, 0.0), DeceptionType.DECOY_THERMAL)
        d2.active = False
        active = engine.active_decoys()
        assert len(active) == 1
        assert active[0].decoy_id == d1.decoy_id


# ── Remove decoy ──────────────────────────────────────────────────────


class TestRemoveDecoy:
    def test_remove(self) -> None:
        engine = _engine()
        decoy = engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.DECOY_RADAR)
        engine.remove_decoy(decoy.decoy_id)
        assert len(engine.active_decoys()) == 0


# ── Camouflage modifier ──────────────────────────────────────────────


class TestCamouflageModifier:
    def test_moving_no_prep(self) -> None:
        mod = DeceptionEngine.camouflage_modifier(posture=0)
        assert mod == pytest.approx(1.0)

    def test_fortified(self) -> None:
        mod = DeceptionEngine.camouflage_modifier(posture=4)
        assert mod < 0.5

    def test_preparation_time(self) -> None:
        mod_0h = DeceptionEngine.camouflage_modifier(posture=2, preparation_time_hours=0.0)
        mod_4h = DeceptionEngine.camouflage_modifier(posture=2, preparation_time_hours=4.0)
        assert mod_4h < mod_0h

    def test_terrain_concealment(self) -> None:
        mod_open = DeceptionEngine.camouflage_modifier(terrain_concealment=0.0)
        mod_forest = DeceptionEngine.camouflage_modifier(terrain_concealment=0.8)
        assert mod_forest < mod_open

    def test_bounded(self) -> None:
        mod = DeceptionEngine.camouflage_modifier(posture=4, preparation_time_hours=10.0, terrain_concealment=1.0)
        assert 0.3 <= mod <= 1.0


# ── False emission ────────────────────────────────────────────────────


class TestFalseEmission:
    def test_creation(self) -> None:
        engine = _engine()
        em = engine.false_emission(Position(0.0, 0.0, 0.0), 9.4, 60.0)
        assert em.emitting is True
        assert em.power_dbm == 60.0
        assert em.frequency_ghz == 9.4


# ── Feint assessment ──────────────────────────────────────────────────


class TestFeintAssessment:
    def test_small_force_low(self) -> None:
        score = DeceptionEngine.feint_assessment(1)
        assert score < 0.5

    def test_large_force_higher(self) -> None:
        score_1 = DeceptionEngine.feint_assessment(1)
        score_10 = DeceptionEngine.feint_assessment(10)
        assert score_10 > score_1

    def test_movement_helps(self) -> None:
        score_static = DeceptionEngine.feint_assessment(5, average_speed=0.0)
        score_moving = DeceptionEngine.feint_assessment(5, average_speed=10.0)
        assert score_moving > score_static

    def test_bounded(self) -> None:
        score = DeceptionEngine.feint_assessment(100, average_speed=100.0)
        assert score <= 1.0


# ── Decoy state round-trip ───────────────────────────────────────────


class TestDecoyState:
    def test_roundtrip_preserves_complete_signature_and_fields(self) -> None:
        sig = SignatureProfile(
            profile_id="d-1-profile",
            unit_type="decoy_sam",
            visual=VisualSignature(height_m=3.1, cross_section_m2=14.0, camouflage_factor=0.65),
            thermal=ThermalSignature(emissivity=0.94, heat_output_kw=410.0, contrast_modifier=1.2),
            radar=RadarSignature(rcs_frontal_m2=22.0, rcs_side_m2=40.0, rcs_rear_m2=16.0),
            acoustic=AcousticSignature(noise_db=78.0, speed_coefficient=1.25),
            electromagnetic=EMSignature(emitting=True, power_dbm=55.0, frequency_ghz=9.4),
        )
        decoy = Decoy(
            decoy_id="d-1",
            position=Position(100.0, 200.0, 35.0),
            deception_type=DeceptionType.DECOY_RADAR,
            signature=sig,
            effectiveness=0.75,
            active=True,
            deploy_time=12.5,
            degradation_rate=0.025,
        )
        state = decoy.get_state()
        assert state["signature"] == sig.to_state()
        restored = Decoy.from_state(state)
        assert restored == decoy
        assert restored.signature == sig

        decoy2 = Decoy(
            decoy_id="other",
            position=Position(0.0, 0.0, 0.0),
            deception_type=DeceptionType.DECOY_VISUAL,
            signature=SignatureProfile(profile_id="other", unit_type="other"),
        )
        decoy2.set_state(state)
        assert decoy2 == decoy
        assert decoy2.signature == sig

    def test_set_state_rejects_atomically_on_missing_or_corrupt_signature(self) -> None:
        original = Decoy(
            decoy_id="d-orig",
            position=Position(10.0, 20.0, 5.0),
            deception_type=DeceptionType.FEINT,
            signature=SignatureProfile(profile_id="orig", unit_type="decoy"),
            effectiveness=0.8,
            active=True,
            deploy_time=4.0,
            degradation_rate=0.02,
        )
        before = original.get_state()
        corrupt = copy.deepcopy(before)
        del corrupt["signature"]
        with pytest.raises(ValueError):
            original.set_state(corrupt)
        assert original.get_state() == before

    @pytest.mark.parametrize(
        "corrupt_fn",
        [
            lambda s: s.__setitem__("position", [1.0, 2.0]),
            lambda s: s.__setitem__("position", [1.0, float("nan"), 0.0]),
            lambda s: s.__setitem__("deception_type", 99),
            lambda s: s.__setitem__("deception_type", True),
            lambda s: s.__setitem__("effectiveness", 1.1),
            lambda s: s.__setitem__("effectiveness", 0.0),  # active=True with effectiveness=0
            lambda s: s.__setitem__("active", 1),
            lambda s: s.__setitem__("deploy_time", -1.0),
            lambda s: s.__setitem__("degradation_rate", -0.01),
            lambda s: s["signature"].__setitem__("profile_id", ""),
        ],
    )
    def test_from_state_rejects_corrupt_decoy(self, corrupt_fn) -> None:
        base = Decoy(
            decoy_id="decoy-0001",
            position=Position(10.0, 20.0, 0.0),
            deception_type=DeceptionType.DECOY_THERMAL,
            signature=SignatureProfile(profile_id="decoy-0001", unit_type="decoy"),
            effectiveness=0.6,
            active=True,
            deploy_time=5.0,
            degradation_rate=0.01,
        ).get_state()
        corrupt_fn(base)
        with pytest.raises(ValueError):
            Decoy.from_state(base, require_canonical_id=True, checkpoint_elapsed_s=10.0)

    def test_from_state_rejects_future_deploy_time(self) -> None:
        state = Decoy(
            decoy_id="decoy-0001",
            position=Position(10.0, 20.0, 0.0),
            deception_type=DeceptionType.FEINT,
            signature=SignatureProfile(profile_id="decoy-0001", unit_type="decoy"),
            deploy_time=15.0,
        ).get_state()
        with pytest.raises(ValueError, match="deploy_time"):
            Decoy.from_state(state, require_canonical_id=True, checkpoint_elapsed_s=10.0)


# ── Engine state round-trip & single DETECTION RNG authority ───────────


class TestEngineState:
    def test_roundtrip_preserves_signature_counter_and_never_duplicates_or_mutates_rng(self) -> None:
        engine = _engine(seed=42)
        custom_sig = SignatureProfile(
            profile_id="sig-m1a2-decoy",
            unit_type="m1a2_decoy",
            visual=VisualSignature(height_m=2.4, cross_section_m2=8.5, camouflage_factor=0.8),
            thermal=ThermalSignature(emissivity=0.95, heat_output_kw=950.0),
            radar=RadarSignature(rcs_frontal_m2=15.0, rcs_side_m2=35.0, rcs_rear_m2=10.0),
            electromagnetic=EMSignature(emitting=True, power_dbm=48.0, frequency_ghz=10.0),
        )
        d1 = engine.deploy_decoy(
            Position(100.0, 200.0, 5.0),
            DeceptionType.DECOY_RADAR,
            effectiveness=0.9,
            signature=custom_sig,
            degradation_rate=0.02,
            deploy_time=10.0,
        )
        d2 = engine.deploy_decoy(
            Position(300.0, 400.0, 0.0),
            DeceptionType.DECOY_THERMAL,
            effectiveness=0.05,
            degradation_rate=0.1,
            deploy_time=15.0,
        )
        d3 = engine.deploy_decoy(
            Position(500.0, 600.0, 0.0),
            DeceptionType.FEINT,
            deploy_time=20.0,
        )
        engine.update_decoys(dt=1.0)
        assert d2.active is False
        assert d2.effectiveness == 0.0
        engine.remove_decoy(d3.decoy_id)

        state = engine.get_state()
        assert set(state) == {"decoys", "decoy_counter"}
        assert "rng_state" not in state
        assert state["decoy_counter"] == 3
        assert list(state["decoys"]) == ["decoy-0001", "decoy-0002"]

        rng2 = np.random.Generator(np.random.PCG64(999))
        rng2_state_before = copy.deepcopy(rng2.bit_generator.state)
        engine2 = DeceptionEngine(rng=rng2)
        engine2.set_state(state)

        assert rng2.bit_generator.state == rng2_state_before
        assert engine2.get_state() == state
        assert len(engine2.active_decoys()) == 1
        assert len(engine2.all_decoys()) == 2
        assert engine2._decoys[d1.decoy_id].signature == custom_sig
        assert engine2._decoys[d2.decoy_id].active is False
        assert engine2.decoy_counter == 3
        d4 = engine2.deploy_decoy(Position(700.0, 800.0, 0.0), DeceptionType.FEINT, deploy_time=25.0)
        assert d4.decoy_id == "decoy-0004"

    def test_stage_state_rejects_duplicate_rng_state_nonmonotonic_and_corrupt_payloads(self) -> None:
        engine = _engine(seed=42)
        engine.deploy_decoy(Position(10.0, 20.0, 0.0), DeceptionType.DECOY_RADAR, deploy_time=5.0)
        valid = engine.get_state()

        # Duplicate rng_state explicitly rejected
        with_rng = copy.deepcopy(valid)
        with_rng["rng_state"] = copy.deepcopy(engine._rng.bit_generator.state)
        with pytest.raises(ValueError, match="rng_state"):
            engine.stage_state(with_rng)

        # Non-monotonic counter (< max ordinal) rejected
        lagging = copy.deepcopy(valid)
        lagging["decoy_counter"] = 0
        with pytest.raises(ValueError, match="monotonic"):
            engine.stage_state(lagging)

        # Non-canonical decoy ID rejected
        bad_id = copy.deepcopy(valid)
        d = bad_id["decoys"].pop("decoy-0001")
        d["decoy_id"] = "d-1"
        bad_id["decoys"]["d-1"] = d
        with pytest.raises(ValueError, match="canonical"):
            engine.stage_state(bad_id)

        # Map key != decoy_id rejected
        mismatch = copy.deepcopy(valid)
        mismatch["decoys"]["decoy-0001"]["decoy_id"] = "decoy-0002"
        mismatch["decoy_counter"] = 2
        with pytest.raises(ValueError, match="disagrees"):
            engine.stage_state(mismatch)

        # Non-canonical key ordering rejected
        engine.deploy_decoy(Position(30.0, 40.0, 0.0), DeceptionType.FEINT, deploy_time=6.0)
        two = engine.get_state()
        reversed_decoys = {
            "decoy-0002": two["decoys"]["decoy-0002"],
            "decoy-0001": two["decoys"]["decoy-0001"],
        }
        with pytest.raises(ValueError, match="canonically ordered"):
            engine.stage_state({"decoys": reversed_decoys, "decoy_counter": 2})

    def test_foreign_and_mutated_plans_reject_atomically_and_allow_retry(self) -> None:
        source = _engine(seed=1)
        source.deploy_decoy(Position(10.0, 20.0, 0.0), DeceptionType.DECOY_RADAR, deploy_time=2.0)
        valid = source.get_state()

        target = _engine(seed=2)
        target.deploy_decoy(Position(99.0, 88.0, 0.0), DeceptionType.FEINT, deploy_time=1.0)
        before = target.get_state()

        foreign_plan = source.stage_state(valid)
        with pytest.raises(ValueError, match="foreign or was mutated"):
            target.commit_state(foreign_plan)
        assert target.get_state() == before

        mutated_plan = target.stage_state(valid)
        mutated_plan._decoys["decoy-0001"].effectiveness = 0.1
        with pytest.raises(ValueError, match="foreign or was mutated"):
            target.commit_state(mutated_plan)
        assert target.get_state() == before

        type_tampered_plan = target.stage_state(valid)
        type_tampered_plan._decoys["decoy-0001"].deception_type = int(DeceptionType.DECOY_RADAR)
        with pytest.raises(ValueError, match="foreign or was mutated"):
            target.commit_state(type_tampered_plan)
        assert target.get_state() == before

        # Retry succeeds
        target.commit_state(target.stage_state(valid))
        assert target.get_state() == valid

    def test_invalid_deploy_does_not_advance_counter(self) -> None:
        engine = _engine(seed=7)
        with pytest.raises(ValueError):
            engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.FEINT, effectiveness=0.0)
        with pytest.raises(ValueError):
            engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.FEINT, deploy_time=-1.0)
        with pytest.raises(ValueError):
            engine.deploy_decoy(Position(0.0, 0.0, 0.0), DeceptionType.FEINT, degradation_rate=-0.1)
        assert engine.decoy_counter == 0
        assert engine.all_decoys() == []
