"""Phase 137 / REM-050 behavioral authority proofs for Escalation and DEW suites.

Verifies every stage of the Completion Evidence Matrix through the production
SimulationRuntimeFactory -> PreparedScenario -> RuntimeSession -> SimulationEngine
path, FastAPI execution/provenance, fresh checkpoint continuation, data
validation, and scenario evaluation:

1. Strict typed schema rejection of unknown, dead, retired, and proxy keys plus
   unambiguous absent (None) vs enabled ({} or typed tuning) contract.
2. Controlled A/B behavioral proof across EscalationLadderConfig fields
   (entry_thresholds, cooldown_s, desperation_weights, stalemate_normalize_s,
   hysteresis_factor) plus explicit absent/disabled control.
3. Real catalog DEW production engagement (de_shorad + iron_beam vs mq9 UAVs;
   no proxy units) with live DEWEngagementEvent publication, charge consumption,
   cooldown enforcement, distinct config A/B differences, and explicit
   absent/disabled control.
4. Fresh checkpoint/restore continuation equality and atomic negative controls
   for both Escalation and DEW live state.
5. Production API execution, provenance fingerprint distinction, event exposure,
   data validation (`scripts/validate_scenario_data.py`), and scenario
   evaluation (`scripts/evaluate_scenarios.py`).
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from api.config import ApiSettings
from api.dependencies import get_settings
from api.main import create_app
from scripts.evaluate_scenarios import run_scenario
from scripts.validate_scenario_data import validate_scenario_loads
from stochastic_warfare.combat.directed_energy import DEWConfig, DEWEngine
from stochastic_warfare.entities.base import UnitStatus
from stochastic_warfare.escalation.ladder import (
    EscalationLadder,
    EscalationLadderConfig,
    EscalationLevel,
)
from stochastic_warfare.simulation.recorder import SimulationRecorder
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.tactical_targeting import TargetingDisposition
from stochastic_warfare.simulation.scenario_config import (
    CampaignScenarioConfig,
    load_campaign_scenario_config,
    parse_campaign_scenario_config,
)

_ROOT = Path(__file__).resolve().parents[3]
_DATA = _ROOT / "data"
_SREBRENICA_PATH = _DATA / "scenarios/srebrenica_1995/scenario.yaml"
_DEW_FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures/dew_air_defense_validation/scenario.yaml"
)


def _minimal_scenario_dict(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Phase 137 Authority Control",
        "date": "2025-06-15T12:00:00Z",
        "duration_hours": 2.0,
        "latitude": 32.0,
        "longitude": 35.0,
        "era": "modern",
        "tick_duration_seconds": 300,
        "terrain": {
            "width_m": 20000,
            "height_m": 20000,
            "cell_size_m": 200,
            "terrain_type": "flat_desert",
        },
        "deployment": {"mode": "manual"},
        "sides": [
            {
                "side": "blue",
                "units": [
                    {"unit_type": "us_rifle_squad", "count": 2, "position": [2000, 10000, 0]},
                ],
                "experience_level": 0.7,
                "morale_initial": "STEADY",
            },
            {
                "side": "red",
                "units": [
                    {"unit_type": "insurgent_squad", "count": 2, "position": [18000, 10000, 0]},
                ],
                "experience_level": 0.7,
                "morale_initial": "STEADY",
            },
        ],
        "objectives": [
            {
                "objective_id": "mid_zone",
                "position": [10000, 10000],
                "radius_m": 1500,
                "type": "territory",
            },
        ],
        "victory_conditions": [
            {"type": "time_expired", "side": "draw", "params": {"max_duration_s": 7200}},
        ],
        "behavior_rules": {
            "blue": {"hold_position": True},
            "red": {"hold_position": True},
        },
        "calibration_overrides": {
            "defensive_sides": ["blue", "red"],
        },
        **overrides,
    }


def _recorder_factory(ctx: Any) -> SimulationRecorder:
    return SimulationRecorder(ctx.event_bus)


def _finish_session(session: Any) -> Any:
    """Continue stepping a session to termination without resetting its recorder."""
    while not session.step():
        pass
    return session.finalize()


def _recorded_by_type(recorder: SimulationRecorder, event_type: str) -> list[dict[str, Any]]:
    return [
        {
            "tick": event.tick,
            "timestamp": event.timestamp.isoformat(),
            "event_type": event.event_type,
            "data": copy.deepcopy(event.data),
        }
        for event in recorder.events
        if event.event_type == event_type
    ]


# ===========================================================================
# 1. Strict Typed Source Contract & Data Validation Dead-Field Rejection
# ===========================================================================


def test_strict_schema_and_absent_vs_enabled_contract() -> None:
    """Reject unknown, dead, retired, and proxy fields; preserve absent vs enabled."""
    bad_dew_blocks: list[dict[str, Any]] = [
        {"enable_dew": True},
        {"enable_dew": False},
        {"enable_laser": True},
        {"enabled": True},
        {"enable_hpm": True},
        {"dew_fire_probability": 0.3},
        {"armored_target_thermal_mass_kj": 5000.0},
        {"unknown_dew_field": 1.0},
        {"base_extinction_per_km": -0.1},
        {"base_extinction_per_km": True},
        {"base_extinction_per_km": "0.2"},
        {"min_transmittance": 1.5},
        {"default_target_thermal_mass_kj": 0.0},
        {"cooldown_multiplier": 0.0},
        {"hpm_reference_range_m": -10.0},
        {"hpm_base_pk": 1.1},
    ]
    for block in bad_dew_blocks:
        with pytest.raises(ValidationError):
            CampaignScenarioConfig.model_validate(_minimal_scenario_dict(dew_config=block))

    bad_esc_blocks: list[dict[str, Any]] = [
        {"enable_escalation": True},
        {"enable_escalation": False},
        {"enabled": True},
        {"active": True},
        {"unknown_escalation_field": 1},
        {"cooldown_s": -1},
        {"hysteresis_factor": 1.2},
        {"desperation_weights": {"casualty": 0.9}},
    ]
    for block in bad_esc_blocks:
        with pytest.raises(ValidationError):
            CampaignScenarioConfig.model_validate(_minimal_scenario_dict(escalation_config=block))

    # Unambiguous absent/disabled vs enabled contract
    absent = parse_campaign_scenario_config(_minimal_scenario_dict())
    assert absent.escalation_config is None
    assert absent.dew_config is None
    assert absent.resolved_escalation_config() is None
    assert absent.resolved_dew_config() is None

    explicit_null = parse_campaign_scenario_config(
        _minimal_scenario_dict(escalation_config=None, dew_config=None),
    )
    assert explicit_null.resolved_escalation_config() is None
    assert explicit_null.resolved_dew_config() is None

    enabled_defaults = parse_campaign_scenario_config(
        _minimal_scenario_dict(escalation_config={}, dew_config={}),
    )
    assert enabled_defaults.resolved_escalation_config() == EscalationLadderConfig()
    assert enabled_defaults.resolved_dew_config() == DEWConfig()


@pytest.mark.test_evidence("behavioral_oracle")
def test_data_validation_accepts_dew_fixture_and_rejects_dead_authored_fields(
    tmp_path: Path,
) -> None:
    """scripts/validate_scenario_data.py accepts valid DEW fixture and rejects dead keys."""
    valid_result = validate_scenario_loads(_DEW_FIXTURE_PATH)
    assert valid_result.ok, valid_result.errors
    assert valid_result.warnings == []

    base_raw = yaml.safe_load(_DEW_FIXTURE_PATH.read_text(encoding="utf-8"))
    dead_cases = [
        ("dew_fire_prob", {"dew_config": {**base_raw["dew_config"], "dew_fire_probability": 0.3}}),
        ("armored_thermal", {"dew_config": {**base_raw["dew_config"], "armored_target_thermal_mass_kj": 5000.0}}),
        ("retired_enable_dew", {"dew_config": {"enable_dew": False}}),
        ("retired_enable_laser", {"dew_config": {"enable_laser": True}}),
        ("retired_enable_esc", {"escalation_config": {"enable_escalation": True}}),
        ("unknown_esc_key", {"escalation_config": {"dead_threshold": 0.5}}),
    ]
    for label, patch in dead_cases:
        bad_path = tmp_path / label / "scenario.yaml"
        bad_path.parent.mkdir(parents=True, exist_ok=True)
        payload = copy.deepcopy(base_raw)
        payload.update(patch)
        bad_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
        res = validate_scenario_loads(bad_path)
        assert not res.ok, f"Expected data validation failure for {label}"


# ===========================================================================
# 2. Escalation Behavioral Authority A/B + Disabled Control + Checkpoint
# ===========================================================================


def test_escalation_distinct_configs_produce_controlled_behavioral_differences() -> None:
    """Two distinct valid escalation configs load exact state and diverge behaviorally."""
    base_cfg = load_campaign_scenario_config(_SREBRENICA_PATH)

    aggressive_dict = {
        "entry_thresholds": [0.0, 0.04, 0.08, 0.14, 0.22, 0.32, 0.44, 0.56, 0.68, 0.80, 0.90],
        "hysteresis_factor": 0.65,
        "cooldown_s": 5.0,
    }
    restrained_dict = {
        "entry_thresholds": [0.0, 0.65, 0.72, 0.78, 0.84, 0.88, 0.91, 0.94, 0.96, 0.98, 0.99],
        "hysteresis_factor": 0.85,
        "cooldown_s": 14400.0,
    }

    def _run_with(esc_block: dict[str, Any] | None):
        cfg = base_cfg.model_copy(deep=True)
        cfg.escalation_config = copy.deepcopy(esc_block)
        prepared = SimulationRuntimeFactory().prepare_config(
            cfg, _DATA, [AnalysisVariant(variant_id="esc")],
        )
        session = prepared.build(
            "esc", seed=42, max_ticks=80, recorder_factory=_recorder_factory,
        )
        session.run_to_completion()
        return prepared, session

    prep_agg, sess_agg = _run_with(aggressive_dict)
    prep_res, sess_res = _run_with(restrained_dict)
    prep_off, sess_off = _run_with(None)

    # Distinct provenance fingerprints for distinct escalation configs
    assert prep_agg.source_fingerprint != prep_res.source_fingerprint
    assert prep_agg.source_fingerprint != prep_off.source_fingerprint

    # Loaded exact typed runtime state
    assert isinstance(sess_agg.context.escalation_engine, EscalationLadder)
    assert sess_agg.context.escalation_engine.config == EscalationLadderConfig.model_validate(
        aggressive_dict,
    )
    assert isinstance(sess_res.context.escalation_engine, EscalationLadder)
    assert sess_res.context.escalation_engine.config == EscalationLadderConfig.model_validate(
        restrained_dict,
    )

    # Disabled/absent control constructs no escalation suite and emits no escalation events
    assert sess_off.context.escalation_engine is None
    assert sess_off.context.political_engine is None
    assert sess_off.context.consequence_engine is None
    assert sess_off.context.war_termination_engine is None
    assert _recorded_by_type(sess_off.recorder, "EscalationLevelChangeEvent") == []
    assert _recorded_by_type(sess_off.recorder, "PoliticalPressureChangeEvent") == []

    # Controlled observable behavioral difference between Config A and Config B
    agg_events = _recorded_by_type(sess_agg.recorder, "EscalationLevelChangeEvent")
    res_events = _recorded_by_type(sess_res.recorder, "EscalationLevelChangeEvent")
    assert len(agg_events) >= 1
    assert sess_agg.context.escalation_engine.current_level > sess_res.context.escalation_engine.current_level
    assert len(agg_events) > len(res_events)


def test_escalation_weights_cooldown_and_hysteresis_all_change_runtime_behavior() -> None:
    """Prove desperation_weights, stalemate_normalize_s, cooldown_s, and hysteresis_factor act live."""
    # 1. Stalemate weight + stalemate_normalize_s + cooldown_s A/B
    fast_stalemate_cfg = parse_campaign_scenario_config(
        _minimal_scenario_dict(
            escalation_config={
                "entry_thresholds": [0.0, 0.20, 0.45, 0.65, 0.75, 0.80, 0.85, 0.90, 0.93, 0.96, 0.99],
                "hysteresis_factor": 0.70,
                "cooldown_s": 300.0,
                "desperation_weights": {
                    "casualty": 0.10,
                    "supply": 0.0,
                    "morale": 0.0,
                    "stalemate": 0.90,
                    "political": 0.0,
                    "stalemate_normalize_s": 1200.0,
                },
            },
        ),
    )
    long_cooldown_cfg = parse_campaign_scenario_config(
        _minimal_scenario_dict(
            escalation_config={
                "entry_thresholds": [0.0, 0.20, 0.45, 0.65, 0.75, 0.80, 0.85, 0.90, 0.93, 0.96, 0.99],
                "hysteresis_factor": 0.70,
                "cooldown_s": 3600.0,
                "desperation_weights": {
                    "casualty": 0.10,
                    "supply": 0.0,
                    "morale": 0.0,
                    "stalemate": 0.90,
                    "political": 0.0,
                    "stalemate_normalize_s": 1200.0,
                },
            },
        ),
    )
    slow_stalemate_cfg = parse_campaign_scenario_config(
        _minimal_scenario_dict(
            escalation_config={
                "entry_thresholds": [0.0, 0.20, 0.45, 0.65, 0.75, 0.80, 0.85, 0.90, 0.93, 0.96, 0.99],
                "hysteresis_factor": 0.70,
                "cooldown_s": 300.0,
                "desperation_weights": {
                    "casualty": 0.10,
                    "supply": 0.0,
                    "morale": 0.0,
                    "stalemate": 0.90,
                    "political": 0.0,
                    "stalemate_normalize_s": 259200.0,
                },
            },
        ),
    )

    def _run_ticks(cfg: CampaignScenarioConfig, ticks: int):
        prepared = SimulationRuntimeFactory().prepare_config(
            cfg, _DATA, [AnalysisVariant(variant_id="run")],
        )
        session = prepared.build(
            "run", seed=17, max_ticks=ticks, recorder_factory=_recorder_factory,
        )
        session.run_to_completion()
        return session

    sess_fast = _run_ticks(fast_stalemate_cfg, ticks=6)  # 1800s elapsed
    sess_long_cd = _run_ticks(long_cooldown_cfg, ticks=6)
    sess_slow_norm = _run_ticks(slow_stalemate_cfg, ticks=6)

    # Short stalemate_normalize_s escalates; long stalemate_normalize_s stays CONVENTIONAL
    assert sess_fast.context.escalation_engine.get_level("blue") >= EscalationLevel.ROE_VIOLATIONS
    assert sess_slow_norm.context.escalation_engine.get_level("blue") == EscalationLevel.CONVENTIONAL

    # Short cooldown allows multi-step climbing across ticks; 3600s cooldown blocks follow-on steps
    fast_blue_events = [
        e for e in _recorded_by_type(sess_fast.recorder, "EscalationLevelChangeEvent")
        if e["data"]["side"] == "blue"
    ]
    long_cd_blue_events = [
        e for e in _recorded_by_type(sess_long_cd.recorder, "EscalationLevelChangeEvent")
        if e["data"]["side"] == "blue"
    ]
    assert len(fast_blue_events) > len(long_cd_blue_events) == 1
    assert sess_fast.context.escalation_engine.get_level("blue") > sess_long_cd.context.escalation_engine.get_level("blue")

    # 2. Hysteresis A/B: escalation under stalemate, then Blue captures objective via
    # reinforcement arrival -> stalemate resets to 0 while domestic/stalemate drops into
    # hysteresis band -> high hysteresis de-escalates back to CONVENTIONAL while low
    # hysteresis remains at ROE_RELAXATION.
    def _hysteresis_scenario(hysteresis_factor: float) -> CampaignScenarioConfig:
        raw = _minimal_scenario_dict(
            duration_hours=2.0,
            tick_duration_seconds=300,
            reinforcements=[
                {
                    "side": "blue",
                    "arrival_time_s": 900.0,  # arrives at t=900s right on mid_zone objective
                    "position": [10000, 10000, 0],
                    "units": [{"unit_type": "us_rifle_squad", "count": 1}],
                },
            ],
            escalation_config={
                "entry_thresholds": [0.0, 0.35, 0.90, 0.92, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99, 1.0],
                "hysteresis_factor": hysteresis_factor,
                "cooldown_s": 300.0,
                "desperation_weights": {
                    "casualty": 0.0,
                    "supply": 0.0,
                    "morale": 0.0,
                    "stalemate": 0.80,
                    "political": 0.20,
                    "stalemate_normalize_s": 1200.0,
                },
            },
        )
        return parse_campaign_scenario_config(raw)

    # At t=300s stalemate=300 -> desp=0.20; at t=600s stalemate=600 -> desp=0.40 > 0.35 -> level 1!
    # At t=900s reinforcement arrives at mid_zone -> objective captured at end of tick 3 ->
    # at t=1200s stalemate resets to 0.0, while domestic pressure from stalemate ticks is ~0.001..0.01
    # Wait: let's add a tiny non-zero floor via morale/casualty or inspect exact desperation!
    # At t=1200s stalemate=0 -> desperation ~= 0.001 < 0.35 * 0.90 = 0.315 (de-escalates!)
    # whereas with hysteresis_factor=0.0, exit_threshold = 0.0 -> desperation > 0 -> stays at level 1!
    sess_deesc = _run_ticks(_hysteresis_scenario(0.90), ticks=6)
    sess_sticky = _run_ticks(_hysteresis_scenario(0.0), ticks=6)

    deesc_blue = [
        e["data"]
        for e in _recorded_by_type(sess_deesc.recorder, "EscalationLevelChangeEvent")
        if e["data"]["side"] == "blue"
    ]
    sticky_blue = [
        e["data"]
        for e in _recorded_by_type(sess_sticky.recorder, "EscalationLevelChangeEvent")
        if e["data"]["side"] == "blue"
    ]
    assert any(d["old_level"] == 0 and d["new_level"] == 1 for d in deesc_blue)
    assert any(d["old_level"] == 1 and d["new_level"] == 0 for d in deesc_blue)
    assert sess_deesc.context.escalation_engine.get_level("blue") == EscalationLevel.CONVENTIONAL

    assert any(d["old_level"] == 0 and d["new_level"] == 1 for d in sticky_blue)
    assert not any(d["new_level"] < d["old_level"] for d in sticky_blue)
    assert sess_sticky.context.escalation_engine.get_level("blue") == EscalationLevel.ROE_RELAXATION


def test_escalation_deterministic_replay_and_fresh_checkpoint_continuation() -> None:
    """Fresh restore + continued execution equals uninterrupted escalation control."""
    cfg = parse_campaign_scenario_config(
        _minimal_scenario_dict(
            escalation_config={
                "entry_thresholds": [0.0, 0.20, 0.45, 0.65, 0.75, 0.80, 0.85, 0.90, 0.93, 0.96, 0.99],
                "hysteresis_factor": 0.70,
                "cooldown_s": 300.0,
                "desperation_weights": {
                    "casualty": 0.10,
                    "supply": 0.0,
                    "morale": 0.0,
                    "stalemate": 0.90,
                    "political": 0.0,
                    "stalemate_normalize_s": 1200.0,
                },
            },
        ),
    )
    prepared = SimulationRuntimeFactory().prepare_config(
        cfg, _DATA, [AnalysisVariant(variant_id="esc_ckpt")],
    )
    donor = prepared.build("esc_ckpt", seed=19, max_ticks=8, recorder_factory=_recorder_factory)
    replay = prepared.build("esc_ckpt", seed=19, max_ticks=8, recorder_factory=_recorder_factory)

    # Advance donor to tick 3 (mid-escalation with active cooldown & stalemate state)
    for _ in range(3):
        assert not donor.step()
    assert donor.context.escalation_engine.get_level("blue") >= EscalationLevel.ROE_RELAXATION
    assert donor.context.escalation_engine.get_stalemate_duration("blue") > 0.0

    snapshot_esc = copy.deepcopy(donor.context.escalation_engine.get_state())
    snapshot_pol = copy.deepcopy(donor.context.political_engine.get_state())
    ckpt_bytes = donor.engine.checkpoint()

    # Continue donor uninterrupted to completion (without resetting recorder)
    donor_result = _finish_session(donor)
    # Full uninterrupted replay matches donor
    replay_result = _finish_session(replay)
    assert replay_result.ticks_executed == donor_result.ticks_executed
    assert replay.context.escalation_engine.get_state() == donor.context.escalation_engine.get_state()
    assert _recorded_by_type(replay.recorder, "EscalationLevelChangeEvent") == _recorded_by_type(
        donor.recorder, "EscalationLevelChangeEvent",
    )

    # Restore into a brand-new fresh session, verify exact time-T state, then continue
    restored = prepared.build("esc_ckpt", seed=19, max_ticks=8, recorder_factory=_recorder_factory)
    restored.engine.restore(ckpt_bytes)
    assert restored.context.escalation_engine.get_state() == snapshot_esc
    assert restored.context.political_engine.get_state() == snapshot_pol

    restored_result = _finish_session(restored)
    assert restored_result.ticks_executed == donor_result.ticks_executed
    assert restored.context.escalation_engine.get_state() == donor.context.escalation_engine.get_state()
    assert restored.context.political_engine.get_state() == donor.context.political_engine.get_state()
    assert _recorded_by_type(restored.recorder, "EscalationLevelChangeEvent") == _recorded_by_type(
        donor.recorder, "EscalationLevelChangeEvent",
    )
    assert _recorded_by_type(restored.recorder, "PoliticalPressureChangeEvent") == _recorded_by_type(
        donor.recorder, "PoliticalPressureChangeEvent",
    )

    # Negative atomic control: restoring into differently configured runtime fails closed
    other_cfg = cfg.model_copy(deep=True)
    other_cfg.escalation_config["cooldown_s"] = 9999.0
    other_prepared = SimulationRuntimeFactory().prepare_config(
        other_cfg, _DATA, [AnalysisVariant(variant_id="other")],
    )
    other_session = other_prepared.build(
        "other", seed=19, max_ticks=8, recorder_factory=_recorder_factory,
    )
    before_other = other_session.engine.checkpoint()
    with pytest.raises(ValueError, match="configuration"):
        other_session.engine.restore(ckpt_bytes)
    assert other_session.engine.checkpoint() == before_other

    # Negative atomic control: tampered escalation_engine state fails before mutation
    tampered_payload = json.loads(ckpt_bytes)
    tampered_payload["context"]["escalation_engine"]["stalemate_duration_s"]["blue"] = -10.0
    fresh_target = prepared.build(
        "esc_ckpt", seed=19, max_ticks=8, recorder_factory=_recorder_factory,
    )
    before_fresh = fresh_target.engine.checkpoint()
    with pytest.raises(ValueError, match="escalation_engine"):
        fresh_target.engine.restore(json.dumps(tampered_payload).encode())
    assert fresh_target.engine.checkpoint() == before_fresh


# ===========================================================================
# 3. DEW Real Catalog Engagement + Config A/B + Disabled Control + Checkpoint
# ===========================================================================


def test_dew_real_catalog_engagement_events_resources_cooldown_and_controls() -> None:
    """Real catalog DEW units (de_shorad, iron_beam) execute engagements with full controls."""
    base_cfg = load_campaign_scenario_config(_DEW_FIXTURE_PATH)

    def _run_dew(dew_block: dict[str, Any] | None, *, max_ticks: int = 12):
        cfg = base_cfg.model_copy(deep=True)
        cfg.dew_config = copy.deepcopy(dew_block)
        prepared = SimulationRuntimeFactory().prepare_config(
            cfg, _DATA, [AnalysisVariant(variant_id="dew")],
        )
        session = prepared.build(
            "dew", seed=42, max_ticks=max_ticks, recorder_factory=_recorder_factory,
        )
        assert session.recorder is not None
        session.recorder.start()
        cooldown_blocks = 0
        while not session.step():
            cooldown_blocks += sum(
                1
                for pic in session.context.tactical_targeting.latest_pictures()
                for dec in pic.decisions
                if dec.shooter_side == "blue"
                and dec.disposition is TargetingDisposition.WEAPON_ON_COOLDOWN
            )
        cooldown_blocks += sum(
            1
            for pic in session.context.tactical_targeting.latest_pictures()
            for dec in pic.decisions
            if dec.shooter_side == "blue"
            and dec.disposition is TargetingDisposition.WEAPON_ON_COOLDOWN
        )
        session.recorder.stop()
        result = session.finalize()
        return prepared, session, result, cooldown_blocks

    # Enabled run (authored typed DEW config)
    prep_on, sess_on, res_on, cooldown_blocks_on = _run_dew(base_cfg.dew_config)
    dew_on = sess_on.context.dew_engine
    assert isinstance(dew_on, DEWEngine)
    assert dew_on.config == DEWConfig.model_validate(base_cfg.dew_config)

    # Verify real catalog DEW weapon/sensor attachments (no proxy units)
    blue_weapons = {
        u.unit_type: [att.weapon.weapon_id for att in sess_on.context.unit_weapons[u.entity_id]]
        for u in sess_on.context.units_by_side["blue"]
    }
    assert blue_weapons == {
        "de_shorad": ["de_shorad_50kw"],
        "iron_beam": ["iron_beam_100kw"],
    }

    on_events = _recorded_by_type(sess_on.recorder, "DEWEngagementEvent")
    assert len(on_events) == dew_on.engagements_executed
    assert dew_on.engagements_executed >= 4
    assert dew_on.hits >= 1
    # Phase 130 (REM-043) enforces DEW cooldown preemptively in tactical targeting
    # via WEAPON_ON_COOLDOWN (honoring DEWConfig.cooldown_multiplier) so weapons
    # on cooldown are gated before invoking DEWEngine.engage().
    assert cooldown_blocks_on >= 2
    assert dew_on.aborts_by_reason.get("cooldown", 0) == 0
    assert all(e["data"]["dew_type"] == "LASER" for e in on_events)
    assert {e["data"]["weapon_id"] for e in on_events} == {"de_shorad_50kw", "iron_beam_100kw"}

    # Verify live resource (charge) and cooldown state mutation on WeaponInstance
    de_shorad_unit = next(u for u in sess_on.context.units_by_side["blue"] if u.unit_type == "de_shorad")
    iron_beam_unit = next(u for u in sess_on.context.units_by_side["blue"] if u.unit_type == "iron_beam")
    shorad_wpn = sess_on.context.unit_weapons[de_shorad_unit.entity_id][0].weapon
    iron_wpn = sess_on.context.unit_weapons[iron_beam_unit.entity_id][0].weapon
    assert shorad_wpn.ammo_state.available("dew_50kw_charge") < 200
    assert iron_wpn.ammo_state.available("dew_100kw_charge") < 100
    assert shorad_wpn._last_fire_time_s > 0.0
    assert iron_wpn._last_fire_time_s > 0.0
    assert any(u.status != UnitStatus.ACTIVE for u in sess_on.context.units_by_side["red"])

    # Explicit absent/disabled control (dew_config=None)
    prep_off, sess_off, _, _ = _run_dew(None)
    assert prep_on.source_fingerprint != prep_off.source_fingerprint
    assert sess_off.context.dew_engine is None
    assert _recorded_by_type(sess_off.recorder, "DEWEngagementEvent") == []
    off_shorad = next(u for u in sess_off.context.units_by_side["blue"] if u.unit_type == "de_shorad")
    off_iron = next(u for u in sess_off.context.units_by_side["blue"] if u.unit_type == "iron_beam")
    assert sess_off.context.unit_weapons[off_shorad.entity_id][0].weapon.ammo_state.available("dew_50kw_charge") == 200
    assert sess_off.context.unit_weapons[off_iron.entity_id][0].weapon.ammo_state.available("dew_100kw_charge") == 100
    assert sess_off.context.unit_weapons[off_shorad.entity_id][0].weapon._last_fire_time_s == float("-inf")
    assert all(u.status == UnitStatus.ACTIVE for u in sess_off.context.units_by_side["red"])

    # Distinct typed DEW config controls:
    # (a) Strict min_transmittance aborts engagements without spending charges
    _, sess_strict_tx, _, _ = _run_dew({**base_cfg.dew_config, "min_transmittance": 0.95}, max_ticks=6)
    assert sess_strict_tx.context.dew_engine.engagements_executed == 0
    assert sess_strict_tx.context.dew_engine.aborts_by_reason.get("low_transmittance", 0) > 0
    assert _recorded_by_type(sess_strict_tx.recorder, "DEWEngagementEvent") == []
    assert all(u.status == UnitStatus.ACTIVE for u in sess_strict_tx.context.units_by_side["red"])

    # (b) Higher cooldown_multiplier reduces fire cadence over identical tick horizon
    _, sess_fast_cd, _, fast_cd_blocks = _run_dew({**base_cfg.dew_config, "cooldown_multiplier": 0.5}, max_ticks=4)
    _, sess_slow_cd, _, slow_cd_blocks = _run_dew({**base_cfg.dew_config, "cooldown_multiplier": 5.0}, max_ticks=4)
    assert sess_fast_cd.context.dew_engine.engagements_executed > sess_slow_cd.context.dew_engine.engagements_executed
    assert slow_cd_blocks > fast_cd_blocks

    # (c) Higher default_target_thermal_mass_kj reduces laser hits over identical tick horizon
    _, sess_soft, _, _ = _run_dew({**base_cfg.dew_config, "default_target_thermal_mass_kj": 10.0}, max_ticks=6)
    _, sess_hard, _, _ = _run_dew({**base_cfg.dew_config, "default_target_thermal_mass_kj": 100000.0}, max_ticks=6)
    assert sess_soft.context.dew_engine.hits > sess_hard.context.dew_engine.hits


def test_dew_deterministic_replay_and_fresh_checkpoint_continuation() -> None:
    """Fresh restore mid-cooldown + continued execution equals uninterrupted DEW run."""
    prepared = SimulationRuntimeFactory().prepare(
        _DEW_FIXTURE_PATH, _DATA, [AnalysisVariant(variant_id="dew_ckpt")],
    )
    donor = prepared.build("dew_ckpt", seed=42, max_ticks=12, recorder_factory=_recorder_factory)
    replay = prepared.build("dew_ckpt", seed=42, max_ticks=12, recorder_factory=_recorder_factory)

    # Step 2 ticks: tick 0 fires both lasers, tick 1 gates both lasers via
    # WEAPON_ON_COOLDOWN (honoring DEWConfig.cooldown_multiplier) mid-cooldown.
    assert not donor.step()
    assert not donor.step()
    assert donor.context.dew_engine.engagements_executed == 2
    cooldown_decisions = [
        dec
        for pic in donor.context.tactical_targeting.latest_pictures()
        for dec in pic.decisions
        if dec.shooter_side == "blue"
    ]
    assert len(cooldown_decisions) == 2
    assert all(
        dec.disposition is TargetingDisposition.WEAPON_ON_COOLDOWN and dec.can_engage is False
        for dec in cooldown_decisions
    )
    elapsed_mid = float(donor.context.clock.elapsed.total_seconds())
    cd_mult = float(donor.context.dew_engine.config.cooldown_multiplier)
    for blue_u in donor.context.units_by_side["blue"]:
        assert not donor.context.unit_weapons[blue_u.entity_id][0].weapon.can_fire_timed(
            elapsed_mid,
            cooldown_multiplier=cd_mult,
        )

    snap_dew = copy.deepcopy(donor.context.dew_engine.get_state())
    snap_weapons = {
        uid: [att.weapon.get_state() for att in atts]
        for uid, atts in donor.context.unit_weapons.items()
    }
    ckpt_bytes = donor.engine.checkpoint()

    # Continue donor uninterrupted (without resetting recorder)
    donor_res = _finish_session(donor)
    replay_res = _finish_session(replay)
    assert replay_res.ticks_executed == donor_res.ticks_executed
    assert replay.context.dew_engine.get_state() == donor.context.dew_engine.get_state()
    assert _recorded_by_type(replay.recorder, "DEWEngagementEvent") == _recorded_by_type(
        donor.recorder, "DEWEngagementEvent",
    )

    # Restore into fresh session, assert exact time-T state, and continue
    restored = prepared.build("dew_ckpt", seed=42, max_ticks=12, recorder_factory=_recorder_factory)
    restored.engine.restore(ckpt_bytes)
    assert restored.context.dew_engine.get_state() == snap_dew
    assert {
        uid: [att.weapon.get_state() for att in atts]
        for uid, atts in restored.context.unit_weapons.items()
    } == snap_weapons

    restored_res = _finish_session(restored)
    assert restored_res.ticks_executed == donor_res.ticks_executed
    assert restored_res.victory_result.winning_side == donor_res.victory_result.winning_side
    assert restored.context.dew_engine.get_state() == donor.context.dew_engine.get_state()
    assert _recorded_by_type(restored.recorder, "DEWEngagementEvent") == _recorded_by_type(
        donor.recorder, "DEWEngagementEvent",
    )
    assert {
        uid: [att.weapon.get_state() for att in atts]
        for uid, atts in restored.context.unit_weapons.items()
    } == {
        uid: [att.weapon.get_state() for att in atts]
        for uid, atts in donor.context.unit_weapons.items()
    }

    # Negative atomic control: legacy format-118 checkpoint rejected when dew_config is enabled
    state_dict = json.loads(ckpt_bytes)
    legacy = {k: v for k, v in state_dict.items() if k != "catalog_revision"} | {
        "checkpoint_version": 118,
    }
    fresh_target = prepared.build(
        "dew_ckpt", seed=42, max_ticks=12, recorder_factory=_recorder_factory,
    )
    before = fresh_target.engine.checkpoint()
    with pytest.raises(ValueError, match="dew_config"):
        fresh_target.engine.restore(
            json.dumps(legacy).encode(),
            legacy_catalog_revision=donor.provenance().catalog_revision,
        )
    assert fresh_target.engine.checkpoint() == before

    # Negative atomic control: differently configured dew_config runtime rejects restore atomically
    other_dew_cfg = load_campaign_scenario_config(_DEW_FIXTURE_PATH)
    other_dew_cfg.dew_config["cooldown_multiplier"] = 3.0
    other_dew_prepared = SimulationRuntimeFactory().prepare_config(
        other_dew_cfg, _DATA, [AnalysisVariant(variant_id="other_dew")],
    )
    other_dew_target = other_dew_prepared.build(
        "other_dew", seed=42, max_ticks=12, recorder_factory=_recorder_factory,
    )
    before_other_dew = other_dew_target.engine.checkpoint()
    with pytest.raises(ValueError, match="configuration"):
        other_dew_target.engine.restore(ckpt_bytes)
    assert other_dew_target.engine.checkpoint() == before_other_dew

    # Negative atomic control: tampered DEW state fails before mutation
    tampered = copy.deepcopy(state_dict)
    tampered["context"]["dew_engine"]["hits"] = 99
    with pytest.raises(ValueError, match="dew_engine"):
        fresh_target.engine.restore(json.dumps(tampered).encode())
    assert fresh_target.engine.checkpoint() == before


# ===========================================================================
# 4. API Execution, Provenance, and Scenario Evaluation
# ===========================================================================


@pytest.mark.asyncio
async def test_api_execution_and_provenance_preserve_escalation_and_dew() -> None:
    """FastAPI validate/run/events/provenance surfaces preserve exact Escalation & DEW state."""
    settings = ApiSettings(db_path=":memory:", data_dir=str(_DATA))
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
        ) as client:
            dew_raw = load_campaign_scenario_config(_DEW_FIXTURE_PATH).model_dump(mode="json")

            # 1. API validation rejects dead/retired fields and accepts typed config
            bad_val = await client.post(
                "/api/scenarios/validate",
                json={"config": {**dew_raw, "dew_config": {"dew_fire_probability": 0.3}}},
            )
            assert bad_val.status_code == 200
            assert bad_val.json()["valid"] is False

            bad_run = await client.post(
                "/api/runs/from-config",
                json={
                    "config": {**dew_raw, "dew_config": {"dew_fire_probability": 0.3}},
                    "seed": 42,
                    "max_ticks": 10,
                },
            )
            assert bad_run.status_code == 422

            ok_val = await client.post("/api/scenarios/validate", json={"config": dew_raw})
            assert ok_val.status_code == 200
            assert ok_val.json() == {"valid": True, "errors": []}

            async def _submit_and_wait(config_dict: dict[str, Any], max_ticks: int) -> tuple[str, dict[str, Any]]:
                resp = await client.post(
                    "/api/runs/from-config",
                    json={"config": config_dict, "seed": 42, "max_ticks": max_ticks},
                )
                assert resp.status_code == 202, resp.text
                run_id = resp.json()["run_id"]
                for _ in range(200):
                    detail_resp = await client.get(f"/api/runs/{run_id}")
                    assert detail_resp.status_code == 200
                    detail = detail_resp.json()
                    if detail["status"] in {"completed", "failed", "cancelled"}:
                        return run_id, detail
                    await asyncio.sleep(0.05)
                pytest.fail(f"Run {run_id} did not reach terminal state")

            # 2. DEW enabled vs disabled API runs preserve distinct provenance & events
            dew_on_id, dew_on_detail = await _submit_and_wait(dew_raw, max_ticks=12)
            assert dew_on_detail["status"] == "completed", dew_on_detail.get("error_message")
            dew_off_raw = {**dew_raw, "dew_config": None}
            dew_off_id, dew_off_detail = await _submit_and_wait(dew_off_raw, max_ticks=12)
            assert dew_off_detail["status"] == "completed", dew_off_detail.get("error_message")

            res_on = dew_on_detail["result"]
            res_off = dew_off_detail["result"]
            assert res_on["config_fingerprint"] != res_off["config_fingerprint"]
            assert res_on["source_fingerprint"] != res_off["source_fingerprint"]
            assert res_on["provenance"]["execution_mode"] == "strict"
            assert res_on["provenance"]["suppressed_failures"] == []

            ev_on = await client.get(
                f"/api/runs/{dew_on_id}/events",
                params={"event_type": "DEWEngagementEvent", "limit": 50},
            )
            assert ev_on.status_code == 200
            assert len(ev_on.json()["events"]) >= 4

            ev_off = await client.get(
                f"/api/runs/{dew_off_id}/events",
                params={"event_type": "DEWEngagementEvent", "limit": 50},
            )
            assert ev_off.status_code == 200
            assert ev_off.json()["events"] == []

            # 3. Escalation enabled API run preserves provenance and exposes escalation events
            esc_raw = _minimal_scenario_dict(
                escalation_config={
                    "entry_thresholds": [0.0, 0.20, 0.45, 0.65, 0.75, 0.80, 0.85, 0.90, 0.93, 0.96, 0.99],
                    "hysteresis_factor": 0.70,
                    "cooldown_s": 300.0,
                    "desperation_weights": {
                        "casualty": 0.10,
                        "supply": 0.0,
                        "morale": 0.0,
                        "stalemate": 0.90,
                        "political": 0.0,
                        "stalemate_normalize_s": 1200.0,
                    },
                },
            )
            esc_id, esc_detail = await _submit_and_wait(esc_raw, max_ticks=6)
            assert esc_detail["status"] == "completed", esc_detail.get("error_message")
            esc_events = await client.get(
                f"/api/runs/{esc_id}/events",
                params={"event_type": "EscalationLevelChangeEvent", "limit": 50},
            )
            assert esc_events.status_code == 200
            assert len(esc_events.json()["events"]) >= 2


def test_scenario_evaluation_exercises_dew_fixture_and_escalation_scenario() -> None:
    """scripts/evaluate_scenarios.py exercises both the DEW fixture and shipped escalation."""
    dew_eval = run_scenario(_DEW_FIXTURE_PATH, _DATA, seed=42)
    assert dew_eval.success, dew_eval.error
    assert dew_eval.victory_side == "blue"
    assert dew_eval.victory_condition == "force_destroyed"
    assert dew_eval.event_type_counts.get("DEWEngagementEvent", 0) >= 4

    esc_eval = run_scenario(_SREBRENICA_PATH, _DATA, seed=42)
    assert esc_eval.success, esc_eval.error
    assert esc_eval.victory_side == "red"
    assert esc_eval.victory_condition == "territory_control"
    assert esc_eval.event_type_counts.get("EscalationLevelChangeEvent", 0) >= 1
