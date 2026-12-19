"""Checkpoint v120 MovementDiagnostics targeting_membership deduplication tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.core.types import Domain, Position
from stochastic_warfare.simulation.aggregation_state import (
    stage_movement_diagnostics_replacement,
)
from stochastic_warfare.simulation.engine import _CHECKPOINT_VERSION
from stochastic_warfare.simulation.loadouts import WeaponModeledRole
from stochastic_warfare.simulation.movement_diagnostics import (
    MovementDecision,
    MovementDiagnostics,
    MovementHoldRevalidationOutcome,
    MovementReason,
    MovementStage,
    MovementTargetingMembership,
)
from stochastic_warfare.simulation.runtime import (
    AnalysisVariant,
    SimulationRuntimeFactory,
)
from stochastic_warfare.simulation.tactical_targeting import (
    ContactSource,
    EffectiveRangeBasis,
    FireControlSource,
    TacticalTargetingDecision,
    TargetingDisposition,
)
from tests.conftest import downgrade_movement_diagnostics_to_legacy_inline

_ROOT = Path(__file__).resolve().parents[3]
_DATA_DIR = _ROOT / "data"
_SCENARIO = _DATA_DIR / "scenarios" / "test_campaign" / "scenario.yaml"


def _decision(
    *,
    engine_tick: int = 1,
    battle_id: str = "battle-alpha",
    shooter_id: str = "blue-1",
    shooter_side: str = "blue",
    target_id: str = "red-1",
    target_side: str = "red",
    ordinal: int = 0,
) -> TacticalTargetingDecision:
    return TacticalTargetingDecision(
        engine_tick=engine_tick,
        logical_time_s=float(engine_tick * 30.0),
        battle_id=battle_id,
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
        contact_source=ContactSource.NON_FOW_LOCAL_OBSERVATION,
        observing_unit_id=shooter_id,
        contact_sensor_source_equipment_index=None,
        contact_sensor_id=None,
        contact_sensor_modeled_role=None,
        contact_time_s=float(engine_tick * 30.0),
        contact_range_m=1_000.0,
        visibility_bound_m=1_000.0,
        sensing_sensor_source_equipment_index=None,
        sensing_sensor_id=None,
        sensing_sensor_modeled_role=None,
        sensing_range_m=1_000.0,
        fire_control_source=FireControlSource.DIRECT_VISUAL,
        fire_control_sensor_source_equipment_index=None,
        fire_control_sensor_id=None,
        fire_control_sensor_modeled_role=None,
        fire_control_range_m=1_000.0,
        disposition=TargetingDisposition.VALID_STANDOFF_HOLD,
        authorized_standoff_m=800.0,
        hold_authorized=True,
        engagement_solution_valid=True,
        sensing_aware_standoff_enabled=True,
        fog_of_war_enabled=False,
        consumable=True,
    )


def _hold(decision: TacticalTargetingDecision) -> MovementHoldRevalidationOutcome:
    assert decision.target_id is not None
    return MovementHoldRevalidationOutcome(
        engine_tick=decision.engine_tick,
        battle_id=decision.battle_id,
        shooter_id=decision.shooter_id,
        target_id=decision.target_id,
        live_distance_m=decision.distance_m,
        disposition=TargetingDisposition.VALID_ENGAGEMENT_SOLUTION,
        hold_authorized=True,
    )


def _movement_decision(
    decision: TacticalTargetingDecision,
    membership: MovementTargetingMembership,
) -> MovementDecision:
    return MovementDecision(
        unit_id=decision.shooter_id,
        side=decision.shooter_side,
        reason=MovementReason.ENGINE_WEAPON_STANDOFF,
        attempted_m=0.0,
        pre_position=Position(0.0, 0.0, 0.0),
        post_position=Position(0.0, 0.0, 0.0),
        targeting_decision=decision,
        targeting_membership=membership,
        hold_revalidation=_hold(decision),
    )


def _two_battle_diagnostics() -> tuple[MovementDiagnostics, dict[str, str]]:
    unit_sides = {
        "blue-1": "blue",
        "blue-2": "blue",
        "blue-3": "blue",
        "red-1": "red",
        "red-2": "red",
    }
    diagnostics = MovementDiagnostics(unit_sides)
    # Record battle-bravo first, then battle-alpha with two different memberships
    # so canonical table ordering must sort by (battle_id, unit_ids), not insertion order.
    membership_bravo = MovementTargetingMembership(
        battle_id="battle-bravo",
        unit_ids=("blue-2", "red-2"),
    )
    membership_alpha_large = MovementTargetingMembership(
        battle_id="battle-alpha",
        unit_ids=("blue-1", "blue-3", "red-1"),
    )
    membership_alpha_small = MovementTargetingMembership(
        battle_id="battle-alpha",
        unit_ids=("blue-1", "red-1"),
    )
    # Equal but distinct object instance across ticks must deduplicate to one key.
    membership_bravo_copy = MovementTargetingMembership(
        battle_id="battle-bravo",
        unit_ids=("blue-2", "red-2"),
    )
    assert membership_bravo is not membership_bravo_copy

    d_bravo_b2 = _decision(
        engine_tick=1,
        battle_id="battle-bravo",
        shooter_id="blue-2",
        shooter_side="blue",
        target_id="red-2",
        target_side="red",
    )
    d_bravo_r2 = _decision(
        engine_tick=1,
        battle_id="battle-bravo",
        shooter_id="red-2",
        shooter_side="red",
        target_id="blue-2",
        target_side="blue",
        ordinal=1,
    )
    obs_t1 = diagnostics.record_batch(
        engine_tick=1,
        stage=MovementStage.TACTICAL,
        battle_id="battle-bravo",
        decisions=(
            _movement_decision(d_bravo_b2, membership_bravo),
            _movement_decision(d_bravo_r2, membership_bravo),
        ),
    )
    # Runtime memory sharing: record_batch preserves shared reference identity.
    assert obs_t1[0].targeting_membership is membership_bravo
    assert obs_t1[1].targeting_membership is membership_bravo

    d_alpha_large = _decision(
        engine_tick=2,
        battle_id="battle-alpha",
        shooter_id="blue-1",
        shooter_side="blue",
        target_id="red-1",
        target_side="red",
    )
    diagnostics.record_batch(
        engine_tick=2,
        stage=MovementStage.TACTICAL,
        battle_id="battle-alpha",
        decisions=(_movement_decision(d_alpha_large, membership_alpha_large),),
    )

    d_alpha_small = _decision(
        engine_tick=3,
        battle_id="battle-alpha",
        shooter_id="blue-1",
        shooter_side="blue",
        target_id="red-1",
        target_side="red",
    )
    diagnostics.record_batch(
        engine_tick=3,
        stage=MovementStage.TACTICAL,
        battle_id="battle-alpha",
        decisions=(_movement_decision(d_alpha_small, membership_alpha_small),),
    )

    d_bravo_t4 = _decision(
        engine_tick=4,
        battle_id="battle-bravo",
        shooter_id="blue-2",
        shooter_side="blue",
        target_id="red-2",
        target_side="red",
    )
    diagnostics.record_batch(
        engine_tick=4,
        stage=MovementStage.TACTICAL,
        battle_id="battle-bravo",
        decisions=(_movement_decision(d_bravo_t4, membership_bravo_copy),),
    )
    return diagnostics, unit_sides


def test_canonical_dedup_table_ordering_and_shared_restore_identity() -> None:
    source, unit_sides = _two_battle_diagnostics()
    state = source.get_state()

    assert set(state) == {
        "units",
        "targeting_memberships",
        "total_observation_count",
        "last_order",
        "next_ordinal",
    }
    # ("battle-alpha", ("blue-1", "blue-3", "red-1"))
    # < ("battle-alpha", ("blue-1", "red-1"))  ('blue-3' < 'red-1')
    # < ("battle-bravo", ("blue-2", "red-2"))
    assert state["targeting_memberships"] == {
        "0": {
            "battle_id": "battle-alpha",
            "unit_ids": ["blue-1", "blue-3", "red-1"],
        },
        "1": {
            "battle_id": "battle-alpha",
            "unit_ids": ["blue-1", "red-1"],
        },
        "2": {
            "battle_id": "battle-bravo",
            "unit_ids": ["blue-2", "red-2"],
        },
    }
    for unit_state in state["units"].values():
        for obs in unit_state["recent_observations"]:
            assert "targeting_membership" not in obs
            assert "targeting_membership_ref" in obs

    blue2_obs = state["units"]["blue-2"]["recent_observations"]
    red2_obs = state["units"]["red-2"]["recent_observations"]
    assert blue2_obs[0]["targeting_membership_ref"] == "2"
    assert blue2_obs[1]["targeting_membership_ref"] == "2"
    assert red2_obs[0]["targeting_membership_ref"] == "2"

    # Round-trip through canonical JSON with sort_keys=True.
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"))
    restored = MovementDiagnostics(unit_sides)
    restored.set_state(json.loads(encoded), expected_unit_sides=unit_sides)
    assert restored.get_state() == state

    # Restored observations referencing the same table key share one frozen instance.
    m_b2_t1 = restored.get_unit("blue-2").recent_observations[0].targeting_membership
    m_b2_t4 = restored.get_unit("blue-2").recent_observations[1].targeting_membership
    m_r2_t1 = restored.get_unit("red-2").recent_observations[0].targeting_membership
    assert m_b2_t1 is m_b2_t4
    assert m_b2_t1 is m_r2_t1


def test_empty_and_non_tactical_diagnostics_emit_empty_membership_table() -> None:
    unit_sides = {"blue-1": "blue", "red-1": "red"}
    diagnostics = MovementDiagnostics(unit_sides)
    empty_state = diagnostics.get_state()
    assert empty_state["targeting_memberships"] == {}

    diagnostics.record_batch(
        engine_tick=1,
        stage=MovementStage.STRATEGIC,
        battle_id="",
        decisions=(
            MovementDecision(
                unit_id="blue-1",
                side="blue",
                reason=MovementReason.NO_TARGET,
                attempted_m=0.0,
                pre_position=Position(0.0, 0.0, 0.0),
                post_position=Position(0.0, 0.0, 0.0),
            ),
        ),
    )
    state = diagnostics.get_state()
    assert state["targeting_memberships"] == {}
    obs = state["units"]["blue-1"]["recent_observations"][0]
    assert obs["targeting_membership_ref"] is None
    assert "targeting_membership" not in obs

    restored = MovementDiagnostics(unit_sides)
    restored.set_state(state, expected_unit_sides=unit_sides)
    assert restored.get_state() == state


def test_multi_digit_membership_table_survives_json_sort_keys_round_trip() -> None:
    """12 distinct memberships test numeric vs lexicographic key order ('10' < '2')."""
    unit_sides = {"blue-1": "blue", "red-1": "red"}
    diagnostics = MovementDiagnostics(unit_sides)
    for idx in range(12):
        battle_id = f"battle-{idx:02d}"
        membership = MovementTargetingMembership(
            battle_id=battle_id,
            unit_ids=("blue-1", "red-1"),
        )
        decision = _decision(engine_tick=idx + 1, battle_id=battle_id)
        diagnostics.record_batch(
            engine_tick=idx + 1,
            stage=MovementStage.TACTICAL,
            battle_id=battle_id,
            decisions=(_movement_decision(decision, membership),),
        )

    state = diagnostics.get_state()
    assert list(state["targeting_memberships"]) == [str(i) for i in range(12)]
    sorted_json = json.dumps(state, sort_keys=True, separators=(",", ":"))
    decoded = json.loads(sorted_json)
    # Confirm JSON sort_keys=True indeed ordered "10" before "2".
    assert list(decoded["targeting_memberships"]).index("10") < list(
        decoded["targeting_memberships"],
    ).index("2")

    restored = MovementDiagnostics(unit_sides)
    restored.set_state(decoded, expected_unit_sides=unit_sides)
    assert restored.get_state() == state


@pytest.mark.parametrize(
    ("corruption", "error_match"),
    (
        ("dangling_ref", "unknown membership"),
        ("non_str_ref", "must be a string or None"),
        ("orphan_entry", "unreferenced entries"),
        ("orphan_on_empty_obs", "unreferenced entries"),
        ("unsorted_table", "canonical order"),
        ("duplicate_table", "duplicate entries"),
        ("gap_keys", "contiguous zero-based canonical strings"),
        ("leading_zero_key", "contiguous zero-based canonical strings"),
        ("int_key", "canonical strings"),
        ("table_not_dict", "must be a mapping"),
        ("missing_table", "invalid key topology"),
        ("inline_in_v120", "invalid movement-observation key topology"),
        ("both_ref_and_inline", "invalid movement-observation key topology"),
        ("unknown_unit_in_table", "outside the checkpoint force roster"),
    ),
)
def test_v120_stage_state_rejects_corrupt_dedup_table_atomically(
    corruption: str,
    error_match: str,
) -> None:
    source, unit_sides = _two_battle_diagnostics()
    invalid: dict[str, Any] = copy.deepcopy(source.get_state())

    if corruption == "dangling_ref":
        invalid["units"]["blue-2"]["recent_observations"][0][
            "targeting_membership_ref"
        ] = "99"
    elif corruption == "non_str_ref":
        invalid["units"]["blue-2"]["recent_observations"][0][
            "targeting_membership_ref"
        ] = 2
    elif corruption == "orphan_entry":
        invalid["targeting_memberships"]["3"] = {
            "battle_id": "battle-zeta",
            "unit_ids": ["blue-1", "red-1"],
        }
    elif corruption == "orphan_on_empty_obs":
        empty = MovementDiagnostics(unit_sides).get_state()
        empty["targeting_memberships"]["0"] = {
            "battle_id": "battle-alpha",
            "unit_ids": ["blue-1", "red-1"],
        }
        invalid = empty
    elif corruption == "unsorted_table":
        invalid["targeting_memberships"]["0"], invalid["targeting_memberships"]["1"] = (
            invalid["targeting_memberships"]["1"],
            invalid["targeting_memberships"]["0"],
        )
    elif corruption == "duplicate_table":
        invalid["targeting_memberships"]["1"] = copy.deepcopy(
            invalid["targeting_memberships"]["0"],
        )
    elif corruption == "gap_keys":
        invalid["targeting_memberships"]["3"] = invalid["targeting_memberships"].pop(
            "2",
        )
    elif corruption == "leading_zero_key":
        invalid["targeting_memberships"]["00"] = invalid["targeting_memberships"].pop(
            "0",
        )
    elif corruption == "int_key":
        invalid["targeting_memberships"][0] = invalid["targeting_memberships"].pop("0")
    elif corruption == "table_not_dict":
        invalid["targeting_memberships"] = []
    elif corruption == "missing_table":
        invalid.pop("targeting_memberships")
    elif corruption == "inline_in_v120":
        obs = invalid["units"]["blue-2"]["recent_observations"][0]
        ref = obs.pop("targeting_membership_ref")
        obs["targeting_membership"] = copy.deepcopy(
            invalid["targeting_memberships"][ref],
        )
    elif corruption == "both_ref_and_inline":
        obs = invalid["units"]["blue-2"]["recent_observations"][0]
        ref = obs["targeting_membership_ref"]
        obs["targeting_membership"] = copy.deepcopy(
            invalid["targeting_memberships"][ref],
        )
    elif corruption == "unknown_unit_in_table":
        invalid["targeting_memberships"]["2"]["unit_ids"].append("zz-unknown")
    else:
        raise AssertionError(f"Unhandled corruption case: {corruption}")

    target = MovementDiagnostics(unit_sides)
    before = target.get_state()
    with pytest.raises(ValueError, match=error_match):
        target.set_state(invalid, expected_unit_sides=unit_sides)
    assert target.get_state() == before


def test_legacy_inline_mode_interns_memberships_and_rejects_mixed_v120_fields() -> None:
    source, unit_sides = _two_battle_diagnostics()
    v120_state = source.get_state()

    legacy_state = copy.deepcopy(v120_state)
    downgrade_movement_diagnostics_to_legacy_inline(legacy_state)
    assert "targeting_memberships" not in legacy_state

    restored = MovementDiagnostics(unit_sides)
    restored.set_state(
        legacy_state,
        expected_unit_sides=unit_sides,
        allow_legacy_inline_membership=True,
    )
    assert restored.get_state() == v120_state
    # Identical inline memberships are interned to one shared frozen object.
    m_b2_t1 = restored.get_unit("blue-2").recent_observations[0].targeting_membership
    m_b2_t4 = restored.get_unit("blue-2").recent_observations[1].targeting_membership
    m_r2_t1 = restored.get_unit("red-2").recent_observations[0].targeting_membership
    assert m_b2_t1 is m_b2_t4
    assert m_b2_t1 is m_r2_t1

    # Strict v120 rejects legacy inline format.
    target = MovementDiagnostics(unit_sides)
    before = target.get_state()
    with pytest.raises(ValueError, match="invalid key topology"):
        target.set_state(legacy_state, expected_unit_sides=unit_sides)
    assert target.get_state() == before

    # Legacy mode rejects v120 table.
    with pytest.raises(ValueError, match="invalid key topology"):
        target.set_state(
            v120_state,
            expected_unit_sides=unit_sides,
            allow_legacy_inline_membership=True,
        )
    assert target.get_state() == before

    # Legacy mode rejects targeting_membership_ref on observation.
    mixed = copy.deepcopy(legacy_state)
    mixed_obs = mixed["units"]["blue-2"]["recent_observations"][0]
    mixed_obs.pop("targeting_membership")
    mixed_obs["targeting_membership_ref"] = "0"
    with pytest.raises(ValueError, match="invalid movement-observation key topology"):
        target.set_state(
            mixed,
            expected_unit_sides=unit_sides,
            allow_legacy_inline_membership=True,
        )
    assert target.get_state() == before

    # Non-boolean flag fails closed.
    with pytest.raises(ValueError, match="must be a boolean"):
        target.stage_state(
            v120_state,
            expected_unit_sides=unit_sides,
            allow_legacy_inline_membership=1,  # type: ignore[arg-type]
        )


def test_production_v119_to_v120_checkpoint_migration_and_version_bounds() -> None:
    """A genuine v119 inline checkpoint migrates cleanly to compact v120 with exact parity."""
    assert _CHECKPOINT_VERSION == 120
    prepared = SimulationRuntimeFactory().prepare(
        _SCENARIO,
        _DATA_DIR,
        (AnalysisVariant(variant_id="v119_migration"),),
    )
    control = prepared.build("v119_migration", seed=40, max_ticks=4, strict_mode=True)
    assert control.step() is False
    cut_v120_bytes = control.engine.checkpoint()
    cut_v120 = json.loads(cut_v120_bytes.decode("utf-8"))
    assert cut_v120["checkpoint_version"] == 120
    v120_movement = cut_v120["context"]["movement_diagnostics"]
    assert "targeting_memberships" in v120_movement
    assert len(v120_movement["targeting_memberships"]) >= 1

    # Construct a genuine v119 payload with inline targeting_membership and embedded catalog_revision.
    v119_state = copy.deepcopy(cut_v120)
    v119_state["checkpoint_version"] = 119
    downgrade_movement_diagnostics_to_legacy_inline(
        v119_state["context"]["movement_diagnostics"],
    )
    v119_bytes = json.dumps(v119_state, sort_keys=True, separators=(",", ":")).encode(
        "utf-8",
    )
    assert len(cut_v120_bytes) < len(v119_bytes)

    # Restore v119 cleanly without legacy_catalog_revision, and prove exact v120 re-save + continuation.
    resumed = prepared.build("v119_migration", seed=999, max_ticks=4, strict_mode=True)
    resumed.engine.restore(v119_bytes)
    assert resumed.engine.checkpoint() == cut_v120_bytes

    # Verify restored targeting_membership objects are shared across units in the same battle.
    restored_memberships = [
        obs.targeting_membership
        for summary in resumed.context.movement_diagnostics.summaries()
        for obs in summary.recent_observations
        if obs.targeting_membership is not None
    ]
    assert len(restored_memberships) >= 2
    assert len({id(m) for m in restored_memberships}) == len(
        v120_movement["targeting_memberships"],
    )

    for _ in range(2):
        assert control.step() == resumed.step()
        assert resumed.engine.checkpoint() == control.engine.checkpoint()

    # Fail-closed version & mixed-format checks on Engine.restore / set_state.
    target = prepared.build("v119_migration", seed=40, max_ticks=4, strict_mode=True)
    before = target.engine.checkpoint()

    # Reject out-of-range and non-int checkpoint versions with "expected 120".
    for bad_version in (117, 121, True, False, None, "120"):
        bad = copy.deepcopy(cut_v120)
        bad["checkpoint_version"] = bad_version
        with pytest.raises(ValueError, match="expected 120"):
            target.engine.set_state(bad)
        assert target.engine.checkpoint() == before

    # v119 requires embedded catalog_revision and rejects legacy_catalog_revision sidecar.
    with pytest.raises(ValueError, match="embedded catalog_revision"):
        target.engine.set_state(
            copy.deepcopy(v119_state),
            legacy_catalog_revision=control.engine.catalog_revision,
        )
    assert target.engine.checkpoint() == before

    v119_missing_rev = {k: v for k, v in v119_state.items() if k != "catalog_revision"}
    with pytest.raises(ValueError, match="catalog_revision"):
        target.engine.set_state(v119_missing_rev)
    assert target.engine.checkpoint() == before

    # v119 rejects v120 targeting_memberships table.
    v119_with_v120_table = copy.deepcopy(cut_v120)
    v119_with_v120_table["checkpoint_version"] = 119
    with pytest.raises(ValueError, match="movement diagnostics"):
        target.engine.set_state(v119_with_v120_table)
    assert target.engine.checkpoint() == before

    # v120 rejects legacy inline targeting_membership format.
    v120_with_inline = copy.deepcopy(v119_state)
    v120_with_inline["checkpoint_version"] = 120
    with pytest.raises(ValueError, match="movement diagnostics"):
        target.engine.set_state(v120_with_inline)
    assert target.engine.checkpoint() == before


def test_aggregation_replacement_compacts_v120_membership_table_and_guards_removed_ids() -> None:
    diagnostics, unit_sides = _two_battle_diagnostics()

    # Removing blue-1 while blue-1 is referenced by surviving red-1? Here blue-1 has the
    # alpha observations and red-1 has none, so test removing red-1 while blue-1 survives:
    # blue-1's targeting membership references red-1 -> MUST fail closed.
    with pytest.raises(ValueError, match="referencing an aggregated unit"):
        stage_movement_diagnostics_replacement(
            diagnostics,
            removed_unit_ids=("red-1",),
            added_unit_sides={"agg-red": "red"},
            expected_unit_sides={
                "blue-1": "blue",
                "blue-2": "blue",
                "blue-3": "blue",
                "red-2": "red",
                "agg-red": "red",
            },
        )

    # Removing all units in battle-alpha (blue-1, blue-3, red-1) while battle-bravo
    # (blue-2, red-2) survives must compact targeting_memberships from 3 entries down to 1
    # ("0") and remap surviving observations from "2" to "0".
    rollback_plan, replacement_plan = stage_movement_diagnostics_replacement(
        diagnostics,
        removed_unit_ids=("blue-1", "blue-3", "red-1"),
        added_unit_sides={"agg-alpha": "blue"},
        expected_unit_sides={
            "agg-alpha": "blue",
            "blue-2": "blue",
            "red-2": "red",
        },
    )
    diagnostics.commit_state(replacement_plan)
    compacted = diagnostics.get_state()
    assert compacted["targeting_memberships"] == {
        "0": {
            "battle_id": "battle-bravo",
            "unit_ids": ["blue-2", "red-2"],
        }
    }
    assert compacted["units"]["blue-2"]["recent_observations"][0][
        "targeting_membership_ref"
    ] == "0"
    assert compacted["units"]["red-2"]["recent_observations"][0][
        "targeting_membership_ref"
    ] == "0"

    # Rollback restores the original 3-entry state cleanly.
    diagnostics.commit_state(rollback_plan)
    assert len(diagnostics.get_state()["targeting_memberships"]) == 3


def _serialize_n_unit_battle(total_units: int) -> tuple[bytes, bytes, MovementDiagnostics, dict[str, str]]:
    n_per_side = total_units // 2
    blue_ids = tuple(f"blue_unit_{i:04d}" for i in range(n_per_side))
    red_ids = tuple(f"red_unit_{i:04d}" for i in range(n_per_side))
    unit_sides = {uid: "blue" for uid in blue_ids} | {uid: "red" for uid in red_ids}
    all_sorted_ids = tuple(sorted(unit_sides))
    shared_membership = MovementTargetingMembership(
        battle_id="battle_scale_0000",
        unit_ids=all_sorted_ids,
    )

    diagnostics = MovementDiagnostics(unit_sides)
    decisions: list[MovementDecision] = []
    for idx, uid in enumerate(blue_ids):
        dec = _decision(
            engine_tick=1,
            battle_id="battle_scale_0000",
            shooter_id=uid,
            shooter_side="blue",
            target_id=red_ids[idx],
            target_side="red",
            ordinal=idx,
        )
        decisions.append(_movement_decision(dec, shared_membership))
    for idx, uid in enumerate(red_ids):
        dec = _decision(
            engine_tick=1,
            battle_id="battle_scale_0000",
            shooter_id=uid,
            shooter_side="red",
            target_id=blue_ids[idx],
            target_side="blue",
            ordinal=n_per_side + idx,
        )
        decisions.append(_movement_decision(dec, shared_membership))

    diagnostics.record_batch(
        engine_tick=1,
        stage=MovementStage.TACTICAL,
        battle_id="battle_scale_0000",
        decisions=decisions,
    )
    v120_state = diagnostics.get_state()
    assert len(v120_state["targeting_memberships"]) == 1

    v120_bytes = json.dumps(v120_state, sort_keys=True, separators=(",", ":")).encode(
        "utf-8",
    )
    inline_state = copy.deepcopy(v120_state)
    downgrade_movement_diagnostics_to_legacy_inline(inline_state)
    inline_bytes = json.dumps(
        inline_state, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return v120_bytes, inline_bytes, diagnostics, unit_sides


def test_scale_regression_500_unit_battle_serialization_is_linear() -> None:
    """500-unit battle movement_diagnostics JSON must scale O(N), not O(N^2)."""
    v120_100, _inline_100, _diag_100, _sides_100 = _serialize_n_unit_battle(100)
    v120_500, inline_500, diagnostics, unit_sides = _serialize_n_unit_battle(500)

    # 5x more units must grow ~5x (linear O(N)), never ~25x (quadratic O(N^2)).
    growth_ratio = len(v120_500) / len(v120_100)
    assert 4.5 <= growth_ratio <= 5.5
    assert len(v120_500) < 1_500_000
    assert len(inline_500) > 4_000_000
    assert len(v120_500) * 3 < len(inline_500)

    # Restore shares one frozen MovementTargetingMembership across all 500 units.
    v120_state = diagnostics.get_state()
    restored = MovementDiagnostics(unit_sides)
    restored.set_state(
        json.loads(v120_500.decode("utf-8")),
        expected_unit_sides=unit_sides,
    )
    assert restored.get_state() == v120_state
    restored_ids = {
        id(restored.get_unit(uid).recent_observations[0].targeting_membership)
        for uid in unit_sides
    }
    assert len(restored_ids) == 1
