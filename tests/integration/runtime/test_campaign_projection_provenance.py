"""A strict, time-only census result identifies its projection without a source file."""

import json
from dataclasses import FrozenInstanceError, asdict, replace
from hashlib import sha256
from pathlib import Path

import pytest

from stochastic_warfare.core import era
from stochastic_warfare.simulation.engine import EngineConfig
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.simulation.scenario import ScenarioLoader, load_campaign_scenario_config
from stochastic_warfare.simulation.victory import VictoryResult
from stochastic_warfare.validation.campaign_data import CampaignDataLoader, HistoricalCampaign
from stochastic_warfare.validation.campaign_result import CampaignResultSummary
from stochastic_warfare.validation.campaign_runner import CampaignRunner, CampaignRunnerConfig, CampaignRunResult

_DATA = Path(__file__).resolve().parents[3] / "data"
_CENSUS = """\
name: Civilian census
date: '2000-01-01T00:00:00Z'
duration_hours: 1
tick_resolution: {strategic_s: 1, operational_s: 1, tactical_s: 1}
victory_conditions: [{type: time_expired, params: {max_duration_s: 2}}]
terrain: {width_m: 100000, height_m: 2000, terrain_type: open_field}
sides:
  - side: civilian
    units: [{unit_type: civilian_noncombatant, count: 1, position: [1000, 1000]}]
  - side: neutral
    units: [{unit_type: civilian_noncombatant, count: 1, position: [99000, 1000]}]
"""


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize("era_id", ["ww1", "modern"])
def test_legacy_civilian_clock_and_seed_reach_actual_run(tmp_path: Path, era_id: str) -> None:
    path = tmp_path / "legacy.yaml"
    start = "2001-03-04T06:06:07+01:00"
    date = "2001-03-04T05:06:07Z"
    base = _CENSUS.replace("date: '2000-01-01T00:00:00Z'\n", "") + f"era: {era_id}\n"
    legacy = base + f"start_time: {start}\nmaster_seed: 0\n"  # unquoted YAML timestamp
    path.write_text(legacy)
    loader = CampaignDataLoader()
    campaign = HistoricalCampaign.model_validate_json(loader.load(path).model_dump_json())
    projected = loader.to_scenario_config(campaign)
    assert projected == load_campaign_scenario_config(path)
    assert (projected.date, projected.master_seed) == (date, 0)
    direct = ScenarioLoader(_DATA).load(path)
    assert direct.clock.get_state()["start"] == "2001-03-04T05:06:07+00:00"
    assert direct.rng_manager.get_state()["master_seed"] == 0
    runner = CampaignRunner(CampaignRunnerConfig(data_dir=str(_DATA),
                            engine_config=EngineConfig(max_ticks=2, snapshot_interval_ticks=1)))
    def run(src, seed, label, expected_seed=0):
        result = runner.run(src, seed=seed)
        result.save_summary(tmp_path / label)
        saved = CampaignResultSummary.load(tmp_path / label)
        (snap,) = result.recorder.snapshots
        assert result.run_result.authoritative and saved.terminated_by == "time_expired"
        assert saved.projection_provenance.authored_registry_id == saved.projection_provenance.resolved_era.value == era_id
        assert saved.seed == snap.state["rng"]["master_seed"] == expected_seed
        assert snap.state["clock"]["current"] == "2001-03-04T05:06:08+00:00"
        assert result.recorder.events[-1].timestamp.isoformat() == "2001-03-04T05:06:09+00:00"
        return result.recorder.get_state()
    observed = run(campaign, None, "legacy.json")
    path.write_text(legacy + f"date: {date}\n")  # Both timestamps are unquoted and have different offsets.
    assert run(loader.load(path), 0, "agree.json") == observed
    assert (tmp_path / "legacy.json").read_bytes() == (tmp_path / "agree.json").read_bytes()

    with pytest.raises(ValueError, match="explicit run seed 73 conflicts with source master_seed 0"):
        runner.run(campaign, seed=73)
    with pytest.warns(UserWarning, match="explicit run seed 73 conflicts with source master_seed 0"):
        override = ScenarioLoader(_DATA).load(path, seed=73)
    assert override.rng_manager.get_state()["master_seed"] == 73 and override.config.master_seed == 0
    path.write_text(legacy + "date: '2001-03-05'\n")
    for read in (loader.load, load_campaign_scenario_config):
        with pytest.raises(ValueError, match="date .* and start_time .*same instant"):
            read(path)
    path.write_text(base + f"start_time: {start}\n")
    run(loader.load(path), None, "fallback.json", expected_seed=42)


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize("entry", ["file", "typed"])
def test_factory_keeps_era_authorship_out_of_effective_identity(tmp_path: Path, entry: str) -> None:
    path = tmp_path / "census.yaml"
    variant = AnalysisVariant(variant_id="census")
    factory = SimulationRuntimeFactory()
    observed = []
    for origin in (None, "modern"):
        path.write_text(_CENSUS if origin is None else _CENSUS + "era: MODERN\n", encoding="utf-8")
        config = CampaignDataLoader.to_scenario_config(CampaignDataLoader().load(path))
        prepared = (factory.prepare(path, _DATA, [variant]) if entry == "file" else
                    factory.prepare_config(config, _DATA, [variant], source_label=str(path)))
        assert prepared.authored_registry_id == origin
        assert prepared.source_config.era == "modern"
        assert ("era" in prepared.source_config.model_fields_set) is (origin is not None)
        assert factory.prepare_config(prepared.source_config, _DATA, [variant]).authored_registry_id == origin
        if entry == "file":
            assert prepared.source_fingerprint == sha256(path.read_bytes()).hexdigest()
        path.unlink()  # Build does not need to re-open the source to recover authorship.
        session = prepared.build("census", seed=40, max_ticks=2, strict_mode=True)
        receipt = session.provenance().era_provenance
        assert asdict(receipt) == dict(authored_registry_id=origin, selected_registry_id="modern", resolved_era=era.Era.MODERN)
        assert not session.step()
        tick_one = session.engine.checkpoint()
        for _ in range(2):
            if session.step():
                break
        terminal = session.finalize()
        assert terminal.authoritative and terminal.ticks_executed == 2
        observed.append((session.config_fingerprint, tick_one, session.engine.checkpoint(), terminal.victory_result))
    assert observed[0] == observed[1]


def test_typed_nondefault_era_cannot_claim_omission(tmp_path: Path) -> None:
    path = tmp_path / "census.yaml"
    path.write_text(_CENSUS + "era: ww1\n", encoding="utf-8")
    config = CampaignDataLoader.to_scenario_config(CampaignDataLoader().load(path))
    config.model_fields_set.discard("era")
    with pytest.raises(ValueError, match="cannot omit era"):
        SimulationRuntimeFactory().prepare_config(config, _DATA, [AnalysisVariant(variant_id="census")])


def test_civilian_batch_era_evidence_and_legacy_schema(tmp_path: Path) -> None:
    from stochastic_warfare.tools._run_helpers import AnalysisRunner, validate_serialized_batch_evidence
    from stochastic_warfare.validation.historical_backtest.runner import _runtime_provenance

    path = tmp_path / "census.yaml"
    path.write_text(_CENSUS, encoding="utf-8")
    prep = SimulationRuntimeFactory().prepare(path, _DATA, [AnalysisVariant(variant_id="census")])
    batch = AnalysisRunner(prep, ("ticks_executed",)).run_variant("census", num_iterations=2, base_seed=40, max_ticks=2)
    payload = json.loads(json.dumps(dict(provenance=batch.provenance_dict(), statistics=batch.statistics_dict(),
                                        ordered_metrics=list(batch.ordered_metrics), raw_metrics=batch.metrics_dict())))
    options = dict(num_iterations=2, base_seed=40, max_ticks=2, completed_iterations=2)
    validate_serialized_batch_evidence(payload, **options)
    # This older artifact schema is intentionally fixed; never run or promote a study here.
    assert "era_provenance" not in _runtime_provenance(batch.runs[0].runtime_provenance).model_dump()
    rows = [r["runtime_provenance"] for r in payload["provenance"]["runs"]]
    assert rows[0]["era_provenance"] == dict(authored_registry_id=None, selected_registry_id="modern", resolved_era="modern")
    rows[1]["era_provenance"]["authored_registry_id"] = "modern"
    with pytest.raises(ValueError, match="era identity is inconsistent"):
        validate_serialized_batch_evidence(payload, **options)
    del rows[1]["era_provenance"]
    with pytest.raises(ValueError, match="era identity is inconsistent"):
        validate_serialized_batch_evidence(payload, **options)
    del rows[0]["era_provenance"]
    validate_serialized_batch_evidence(payload, **options)  # Legacy, no backfill.
    assert all("era_provenance" not in row for row in rows)


@pytest.mark.test_evidence("behavioral_oracle")
@pytest.mark.parametrize(
    ("label", "authored", "selected", "physical"),
    [
        ("Modern", "modern", "modern", era.Era.MODERN),
        ("WW1", "ww1", "ww1", era.Era.WW1),
        ("CENSUS-ALIAS", "census-alias", "census-alias", era.Era.WW1),
    ],
)
def test_strict_result_identifies_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    authored: str,
    selected: str,
    physical: era.Era,
) -> None:
    if selected == "census-alias":
        monkeypatch.setattr(era, "_ERA_REGISTRY", era._ERA_REGISTRY.copy())
        era.register_era_config(selected, era.get_era_config("ww1"))

    path = tmp_path / "source.yaml"
    path.write_text(_CENSUS + f"era: {label}\n", encoding="utf-8")
    campaign = CampaignDataLoader().load(path)
    path.unlink()  # The runner receives a typed object, not a file identity.
    variant = AnalysisVariant(variant_id="campaign-validation")
    expected = SimulationRuntimeFactory().prepare_config(
        CampaignDataLoader.to_scenario_config(campaign),
        _DATA,
        (variant,),
    )
    runner = CampaignRunner(
        CampaignRunnerConfig(data_dir=str(_DATA), engine_config=EngineConfig(max_ticks=2, snapshot_interval_ticks=1))
    )
    result = runner.run(campaign, seed=40)

    assert result.run_result is not None and result.run_result.authoritative
    assert result.runtime_provenance is not None and result.runtime_provenance.authoritative
    assert (result.seed, result.ticks_executed, result.terminated_by) == (40, 2, "time_expired")
    assert result.recorder is not None and not result.recorder.events_of_type("EngagementEvent")
    (snapshot,) = result.recorder.snapshots
    (west,) = result.final_units_by_side["civilian"]
    (east,) = result.final_units_by_side["neutral"]
    assert east.position.easting - west.position.easting > 90_000
    for unit in (west, east):
        assert unit.unit_type == "civilian_noncombatant" and not unit.equipment
        assert not snapshot.state["unit_weapon_states"].get(unit.entity_id)
        assert not snapshot.state["unit_sensor_states"].get(unit.entity_id)
    live = snapshot.state["era_runtime_contract"]
    assert (live["selected_registry_id"], live["era"]) == (selected, physical.value)

    record = result.projection_provenance
    assert record is not None and record.resolved_era is physical
    assert asdict(result.runtime_provenance.era_provenance) == {
        "authored_registry_id": authored, "selected_registry_id": selected, "resolved_era": physical,
    }
    assert json.loads(json.dumps(asdict(record))) == {
        "projected_source_fingerprint": expected.source_fingerprint,
        "effective_config_fingerprint": expected.variant(variant.variant_id).config_fingerprint,
        "variant_id": variant.variant_id,
        "authored_registry_id": authored,
        "selected_registry_id": live["selected_registry_id"],
        "resolved_era": live["era"],
    }
    with pytest.raises(FrozenInstanceError):
        record.authored_registry_id = "edited"
    if selected == "census-alias":
        # Restore the actual strict runner's snapshot, not a hand-built era record.
        fresh = expected.build(variant.variant_id, seed=40, max_ticks=2)
        fresh.context.set_state(snapshot.state)
        contract = fresh.context.era_runtime_contract
        assert (contract.selected_registry_id, contract.era) == ("census-alias", era.Era.WW1)
        assert fresh.context.clock.tick_count == snapshot.tick

        # The file describes the completed run, not the registry at save time.
        era.register_era_config(selected, era.get_era_config("modern"))
        assert era.get_era_config(selected).era is era.Era.MODERN
        target = tmp_path / "census-result.json"
        result.save_summary(target)
        # Any registry read during reload would fail; the source YAML is gone too.
        monkeypatch.setattr(era, "_ERA_REGISTRY", None)
        loaded = CampaignResultSummary.load(target)
        assert loaded.projection_provenance == record
        assert loaded.format == "campaign-run-summary-v2"
        assert loaded.catalog_revision == result.runtime_provenance.catalog_revision
        assert (
            loaded.projection_provenance.authored_registry_id,
            loaded.projection_provenance.selected_registry_id,
            loaded.projection_provenance.resolved_era,
        ) == ("census-alias", "census-alias", era.Era.WW1)
        assert (loaded.seed, loaded.ticks_executed, loaded.duration_simulated_s, loaded.terminated_by) == (
            40, 2, result.duration_simulated_s, "time_expired",
        )
        assert loaded.winning_side == result.victory_result.winning_side
        original = target.read_bytes()
        with pytest.raises(FileExistsError):
            result.save_summary(target)
        assert target.read_bytes() == original

        # Don't repair missing era identity by consulting the registry or by
        # silently choosing the last of two conflicting fields.
        bad = tmp_path / "invalid.json"
        raw = json.loads(original)
        del raw["projection_provenance"]["resolved_era"]
        bad.write_text(json.dumps(raw), encoding="utf-8")
        with pytest.raises(ValueError, match="resolved_era"):
            CampaignResultSummary.load(bad)
        bad.write_bytes(original.replace(b'"resolved_era":', b'"resolved_era":"modern","resolved_era":'))
        with pytest.raises(ValueError, match="duplicate"):
            CampaignResultSummary.load(bad)


def test_unregistered_authored_era_does_not_return_a_default_result(tmp_path: Path) -> None:
    path = tmp_path / "unknown.yaml"
    path.write_text(_CENSUS + "era: unregistered-census-era\n", encoding="utf-8")
    campaign = CampaignDataLoader().load(path)
    runner = CampaignRunner(CampaignRunnerConfig(data_dir=str(_DATA), engine_config=EngineConfig(max_ticks=2)))
    with pytest.raises(ValueError, match="Unknown era 'unregistered-census-era'"):
        runner.run(campaign, seed=40)


def test_unlabelled_census_cannot_produce_a_validation_result(tmp_path: Path) -> None:
    path = tmp_path / "modern.yaml"  # Neither the filename nor the date supplies an era.
    path.write_text(_CENSUS, encoding="utf-8")
    campaign = CampaignDataLoader().load(path)
    assert "era" not in campaign.model_dump()
    # Era admission must not depend on an accessible production data catalog.
    config = CampaignRunnerConfig(data_dir=str(tmp_path / "no-catalog"), engine_config=EngineConfig(max_ticks=2))
    with pytest.raises(ValueError, match="explicit.*era"):
        CampaignRunner(config).run(campaign, seed=40)

def test_regression_only_census_keeps_runtime_default_separate_from_authored_era(tmp_path: Path) -> None:
    path = tmp_path / "source.yaml"
    path.write_text(_CENSUS, encoding="utf-8")
    campaign = CampaignDataLoader().load(path)
    # Diagnostics can still measure legacy behavior, but not under a validation identity.
    result = CampaignRunner(CampaignRunnerConfig(
        data_dir=str(_DATA), engine_config=EngineConfig(max_ticks=2), purpose="regression",
    )).run(campaign, seed=40)
    record = result.projection_provenance
    assert record is not None
    assert (record.authored_registry_id, record.selected_registry_id, record.resolved_era) == (
        None, "modern", era.Era.MODERN,
    )
    assert record.variant_id == "campaign-regression"
    assert result.runtime_provenance is not None and result.runtime_provenance.authoritative
    assert "era" not in campaign.model_dump()
    target = tmp_path / "regression.json"
    result.save_summary(target)
    saved = CampaignResultSummary.load(target)
    assert saved.projection_provenance == record
    assert saved.catalog_revision == result.runtime_provenance.catalog_revision
    unrecorded = tmp_path / "unrecorded.json"
    with pytest.raises(ValueError, match="runtime catalog provenance"):
        replace(result, runtime_provenance=None).save_summary(unrecorded)
    assert not unrecorded.exists()


def test_campaign_cutoff_has_no_winner_after_reopening(tmp_path: Path) -> None:
    source = tmp_path / "census.yaml"
    source.write_text(_CENSUS + "era: modern\n")
    campaign = CampaignDataLoader().load(source)
    result = CampaignRunner(CampaignRunnerConfig(
        data_dir=str(_DATA), engine_config=EngineConfig(max_ticks=1),
    )).run(campaign, seed=40)
    path = tmp_path / "census.json"
    result.save_summary(path)
    saved = CampaignResultSummary.load(path)
    assert saved.terminated_by == "max_ticks"
    assert saved.winning_side == result.victory_result.winning_side
    assert saved.outcome == result.run_result.outcome
    assert saved.outcome.right_censored and saved.outcome.winner is None
    with pytest.raises(ValueError, match="terminal cause"):
        replace(result, terminated_by="time_expired").save_summary(tmp_path / "forged.json")


def test_summary_catalog_revision_is_required_only_in_v2(tmp_path: Path) -> None:
    legacy = {
        "format": "campaign-run-summary-v1", "seed": 40, "ticks_executed": 2, "duration_simulated_s": 2.0,
        "terminated_by": "time_expired", "winning_side": "draw",
        "projection_provenance": dict(projected_source_fingerprint="a"*64, effective_config_fingerprint="b"*64,
                                      variant_id="campaign-validation", authored_registry_id="modern",
                                      selected_registry_id="modern", resolved_era="modern"),
    }
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(legacy))
    old = CampaignResultSummary.load(path)
    assert old.catalog_revision is None and old.model_dump(mode="json") == legacy
    with pytest.raises(ValueError, match="read-only"):
        old.write_new(tmp_path / "copy.json")
    assert not (tmp_path / "copy.json").exists()
    for fields in ({"catalog_revision": None}, {"catalog_revision": "c"*64},
                   {"format": "campaign-run-summary-v2"},
                   *({"format": "campaign-run-summary-v2", "catalog_revision": value}
                     for value in (None, "", "c"*63, "c"*65, "C"*64, "z"*64, 123))):
        path.write_text(json.dumps(legacy | fields))
        with pytest.raises(ValueError, match="catalog_revision"):
            CampaignResultSummary.load(path)
    for bad_cause in ("cancelled", "unknown_cause"):
        path.write_text(json.dumps(legacy | {"terminated_by": bad_cause}))
        with pytest.raises(ValueError, match="unsupported campaign terminal cause"):
            CampaignResultSummary.load(path)


def test_manual_result_does_not_claim_a_projection(tmp_path: Path) -> None:
    result = CampaignRunResult(1, 0, 0.0, VictoryResult(game_over=False), None, {}, {}, "")
    assert result.projection_provenance is None
    target = tmp_path / "manual.json"
    with pytest.raises(ValueError, match="without recorded projection"):
        result.save_summary(target)
    assert not target.exists()
