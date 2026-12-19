"""Phase 120 / REM-033 v119 TYPED_ATOMIC checkpoint continuation & determinism tests."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.logistics.prisoners import PrisonerStatus
from stochastic_warfare.morale.state import MoraleState
from stochastic_warfare.simulation.aggregation_state import (
    unsupported_aggregation_owner_names,
)
from tests.conftest import make_versionless_legacy_morale_checkpoint
from tests.integration.morale.test_surrender_pow_lifecycle import (
    _build_session,
    _step_until_surrender,
    _surrender_scenario_payload,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def _assert_atomic_reject(
    target_session: Any,
    payload: dict[str, Any],
    *,
    expected: str,
    legacy_catalog_revision: str | None = None,
) -> None:
    before = target_session.engine.checkpoint()
    with pytest.raises(ValueError, match=expected):
        target_session.engine.set_state(
            payload,
            legacy_catalog_revision=legacy_catalog_revision,
        )
    assert target_session.engine.checkpoint() == before


def test_v119_fresh_and_in_place_continuation_across_surrender_pow_custody_and_evacuation() -> None:
    """Fresh and in-place v119 continuation matches donor byte-for-byte through evacuation."""
    payload = _surrender_scenario_payload(
        with_logistics=True,
        with_depot=True,
        route_condition=1.0,
        blue_rations=60.0,
        blue_water=120.0,
    )
    donor = _build_session(payload, seed=120, max_ticks=30)
    fresh = _build_session(payload, seed=999, max_ticks=30)
    in_place = _build_session(payload, seed=120, max_ticks=30)

    donor.recorder.start()
    try:
        _step_until_surrender(donor)
        # Advance 4 more ticks into active PROCESSING/HELD custody with Class I consumption & guard fatigue
        for _ in range(4):
            donor.step()
        assert donor.context.prisoner_engine.total_prisoners() > 0

        cut_bytes = donor.engine.checkpoint()
        cut_dict = json.loads(cut_bytes)
        assert cut_dict["checkpoint_version"] == 120
        assert cut_dict["context"]["prisoner_engine"]["schema_version"] == 2
        assert len(cut_dict["context"]["prisoner_engine"]["surrender_records"]) >= 1
        assert len(cut_dict["context"]["prisoner_engine"]["groups"]) >= 1

        # Mutate in-place session far past cut before restoring
        for _ in range(12):
            in_place.step()
        assert in_place.engine.checkpoint() != cut_bytes

        # Restore into both fresh and mutated in-place runtimes
        fresh.engine.restore(cut_bytes)
        in_place.engine.restore(cut_bytes)
        assert fresh.engine.checkpoint() == cut_bytes
        assert in_place.engine.checkpoint() == cut_bytes
        assert fresh.context.prisoner_engine.get_state() == donor.context.prisoner_engine.get_state()
        assert in_place.context.prisoner_engine.get_state() == donor.context.prisoner_engine.get_state()

        # Continue all three runtimes through auto-evacuation and compare byte-for-byte
        fresh.recorder.start()
        in_place.recorder.start()
        try:
            for _ in range(16):
                d_done = donor.step()
                f_done = fresh.step()
                i_done = in_place.step()
                assert f_done == d_done
                assert i_done == d_done
        finally:
            fresh.recorder.stop()
            in_place.recorder.stop()
    finally:
        donor.recorder.stop()

    final_donor = donor.engine.checkpoint()
    assert fresh.engine.checkpoint() == final_donor
    assert in_place.engine.checkpoint() == final_donor
    assert fresh.recorder.get_state() == donor.recorder.get_state()
    assert in_place.recorder.get_state() == donor.recorder.get_state()
    assert all(
        g.status == PrisonerStatus.EVACUATED
        for g in donor.context.prisoner_engine.groups.values()
    )


@pytest.mark.test_evidence("structural_only")
def test_v119_split_brain_tamper_matrix_rejects_atomically() -> None:
    """Every split-brain tamper between PrisonerEngine, MoraleRuntime, and roster rejects atomically."""
    payload = _surrender_scenario_payload(with_logistics=True, with_depot=False)
    donor = _build_session(payload, seed=120, max_ticks=20)
    target = _build_session(payload, seed=777, max_ticks=20)

    _step_until_surrender(donor)
    donor.step()
    donor.step()
    valid = json.loads(donor.engine.checkpoint())
    surr_uid = sorted(valid["context"]["prisoner_engine"]["surrender_records"])[0]
    gid = sorted(valid["context"]["prisoner_engine"]["groups"])[0]

    # 1. Missing prisoner_engine key
    bad = copy.deepcopy(valid)
    del bad["context"]["prisoner_engine"]
    _assert_atomic_reject(target, bad, expected="context key topology")

    # 2. Wrong schema_version
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["schema_version"] = 99
    _assert_atomic_reject(target, bad, expected="schema_version")

    # 3. Flipped runtime_owned
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["runtime_owned"] = False
    _assert_atomic_reject(target, bad, expected="runtime_owned")

    # 4. MoraleRuntime reverted to STEADY/ACTIVE while surrender_record still claims surrender
    bad = copy.deepcopy(valid)
    for u in bad["context"]["units_by_side"]["red"]:
        if u["entity_id"] == surr_uid:
            u["status"] = int(UnitStatus.ACTIVE)
    bad["context"]["morale_runtime"]["active_records"][surr_uid]["current_state"] = int(
        MoraleState.STEADY,
    )
    _assert_atomic_reject(target, bad, expected="incompatible status|MoraleState.SURRENDERED")

    # 5. MoraleRuntime last_transition_time_s disagrees with surrender_time_s
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["surrender_records"][surr_uid]["surrender_time_s"] = 0.0
    bad["context"]["prisoner_engine"]["groups"][gid]["captured_time_s"] = 0.0
    _assert_atomic_reject(target, bad, expected="last_transition_time_s")

    # 6. Unknown capturing_unit_id
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["surrender_records"][surr_uid]["capturing_unit_id"] = "ghost"
    bad["context"]["prisoner_engine"]["groups"][gid]["capturing_unit_id"] = "ghost"
    _assert_atomic_reject(target, bad, expected="unknown capturing unit")

    # 7. Personnel conservation mismatch in PrisonerGroup
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["groups"][gid]["count"] += 1
    _assert_atomic_reject(target, bad, expected="conservation")

    # 8. Orphan PrisonerGroup without matching surrender_record
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["groups"]["pow_999"] = copy.deepcopy(
        bad["context"]["prisoner_engine"]["groups"][gid],
    )
    bad["context"]["prisoner_engine"]["groups"]["pow_999"]["group_id"] = "pow_999"
    bad["context"]["prisoner_engine"]["groups"]["pow_999"]["surrendering_unit_id"] = "unknown_u"
    bad["context"]["prisoner_engine"]["next_id"] = 999
    _assert_atomic_reject(target, bad, expected="matching surrender record")

    # 9. Status invariant violation: EVACUATED with empty destination
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["groups"][gid]["status"] = "EVACUATED"
    bad["context"]["prisoner_engine"]["groups"][gid]["evacuation_destination_id"] = ""
    _assert_atomic_reject(target, bad, expected="EVACUATED invariants")

    # 10. Class I accounting violation: consumed + shortfall > demand
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["groups"][gid]["cumulative_ration_consumed"] = 9999.0
    _assert_atomic_reject(target, bad, expected="exceeds demand")

    # 11. next_id precedes existing group ordinal
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["next_id"] = 0
    _assert_atomic_reject(target, bad, expected="next_id")

    # 12. Forged member ID not present on surrendering unit
    bad = copy.deepcopy(valid)
    rec = bad["context"]["prisoner_engine"]["surrender_records"][surr_uid]
    grp = bad["context"]["prisoner_engine"]["groups"][gid]
    if rec["captured_member_ids"]:
        fake_id = "forged_member_999"
        rec["captured_member_ids"][0] = fake_id
        grp["held_member_ids"][0] = fake_id
        _assert_atomic_reject(target, bad, expected="unknown members")

    # 13. Blanking escaped_member_ids to [] when personnel_escaped > 0 rejects atomically
    esc_uid = next(
        uid
        for uid, r in sorted(valid["context"]["prisoner_engine"]["surrender_records"].items())
        if r["personnel_escaped"] > 0 and r["personnel_surrendered"] > 0
    )
    esc_gid = valid["context"]["prisoner_engine"]["surrender_records"][esc_uid]["prisoner_group_id"]
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["surrender_records"][esc_uid]["escaped_member_ids"] = []
    _assert_atomic_reject(target, bad, expected="escaped_member_ids length disagrees")

    # 14. Blanking captured_member_ids and group held_member_ids to [] rejects atomically
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["surrender_records"][esc_uid]["captured_member_ids"] = []
    bad["context"]["prisoner_engine"]["groups"][esc_gid]["held_member_ids"] = []
    _assert_atomic_reject(target, bad, expected="captured_member_ids length disagrees")

    # 15. Blanking group held_member_ids alone while surrender_record remains intact rejects atomically
    bad = copy.deepcopy(valid)
    bad["context"]["prisoner_engine"]["groups"][esc_gid]["held_member_ids"] = []
    _assert_atomic_reject(target, bad, expected="member ID lengths disagree")


def test_populated_prisoner_engine_rejects_aggregation_while_empty_allows() -> None:
    """Empty prisoner_engine is compatible with aggregation; populated state fails closed."""
    session = _build_session(
        _surrender_scenario_payload(with_logistics=False, with_depot=False),
        seed=120,
        max_ticks=15,
    )
    assert "prisoner_engine" not in unsupported_aggregation_owner_names(session.context)

    _step_until_surrender(session)
    assert len(session.context.prisoner_engine.surrender_records) >= 1
    assert "prisoner_engine" in unsupported_aggregation_owner_names(session.context)


def test_versionless_legacy_checkpoint_rules_for_prisoner_engine() -> None:
    """Versionless checkpoint without prisoner_engine migrates iff no unit is SURRENDERED."""
    payload = _surrender_scenario_payload(with_logistics=False, with_depot=False)
    donor = _build_session(payload, seed=120, max_ticks=10)
    target = _build_session(payload, seed=120, max_ticks=10)
    revision = donor.provenance().catalog_revision

    legacy = make_versionless_legacy_morale_checkpoint(json.loads(donor.engine.checkpoint()))
    legacy["context"].pop("prisoner_engine", None)
    target.engine.set_state(legacy, legacy_catalog_revision=revision)
    assert target.context.prisoner_engine.total_prisoners() == 0

    # If a unit is SURRENDERED in versionless checkpoint without prisoner_engine, reject atomically
    bad_legacy = copy.deepcopy(legacy)
    bad_legacy["context"]["units_by_side"]["red"][0]["status"] = int(UnitStatus.SURRENDERED)
    red_uid = bad_legacy["context"]["units_by_side"]["red"][0]["entity_id"]
    bad_legacy["context"]["morale_states"][red_uid] = int(MoraleState.SURRENDERED)
    bad_legacy["context"]["morale_machine"]["unit_states"][red_uid]["current_state"] = int(
        MoraleState.SURRENDERED,
    )
    _assert_atomic_reject(
        target,
        bad_legacy,
        expected="omit prisoner_engine when units are SURRENDERED",
        legacy_catalog_revision=revision,
    )


def test_cross_process_pythonhashseed_determinism_with_surrender_and_pow_lifecycle() -> None:
    """PYTHONHASHSEED=1 vs 999 produce byte-identical v119 checkpoints across surrender & POWs."""
    script = (
        "import hashlib\n"
        "from tests.integration.morale.test_surrender_pow_lifecycle import "
        "_build_session, _surrender_scenario_payload\n"
        "payload = _surrender_scenario_payload(with_logistics=True, with_depot=True, route_condition=1.0)\n"
        "s = _build_session(payload, seed=120, max_ticks=30)\n"
        "for _ in range(18):\n"
        "    s.step()\n"
        "cp = s.engine.checkpoint()\n"
        "print(len(cp), hashlib.sha256(cp).hexdigest(), s.context.prisoner_engine.total_evacuated_prisoners())\n"
    )
    outputs: list[str] = []
    for hash_seed in ("1", "999"):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = hash_seed
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        outputs.append(proc.stdout.strip())
    assert outputs[0] == outputs[1]
    byte_len, digest, evac_count = outputs[0].split()
    assert int(byte_len) > 1000
    assert len(digest) == 64
    assert int(evac_count) > 0
