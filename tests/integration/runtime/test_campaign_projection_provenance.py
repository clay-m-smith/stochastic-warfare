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


def test_mismatched_provenance_and_non_authoritative_summary_rejected(tmp_path: Path) -> None:
    from stochastic_warfare.simulation.engine import RuntimeExecutionMode

    source = tmp_path / "ww1.yaml"
    source.write_text(_CENSUS + "era: WW1\n", encoding="utf-8")
    campaign = CampaignDataLoader().load(source)
    result = CampaignRunner(
        CampaignRunnerConfig(data_dir=str(_DATA), engine_config=EngineConfig(max_ticks=2)),
    ).run(campaign, seed=40)
    assert result.projection_provenance is not None
    assert result.runtime_provenance is not None

    mismatched_projection = replace(
        result,
        projection_provenance=replace(
            result.projection_provenance,
            authored_registry_id="modern",
            selected_registry_id="modern",
            resolved_era=era.Era.MODERN,
        ),
    )
    target = tmp_path / "mismatched.json"
    with pytest.raises(ValueError, match="projection provenance era identity disagrees"):
        mismatched_projection.save_summary(target)
    assert not target.exists()

    non_authoritative = replace(
        result,
        runtime_provenance=replace(
            result.runtime_provenance,
            execution_mode=RuntimeExecutionMode.DEGRADED,
        ),
    )
    with pytest.raises(ValueError, match="non-authoritative runtime provenance"):
        non_authoritative.save_summary(target)
    assert not target.exists()

    # Persisted summary with omitted authored era cannot claim a non-default selected registry ID.
    bad_regression = {
        "format": "campaign-run-summary-v2",
        "catalog_revision": result.runtime_provenance.catalog_revision,
        "seed": 40,
        "ticks_executed": 2,
        "duration_simulated_s": 2.0,
        "terminated_by": "time_expired",
        "winning_side": "draw",
        "projection_provenance": {
            "projected_source_fingerprint": "a" * 64,
            "effective_config_fingerprint": "b" * 64,
            "variant_id": "campaign-regression",
            "authored_registry_id": None,
            "selected_registry_id": "ww1",
            "resolved_era": "ww1",
        },
    }
    bad_path = tmp_path / "bad-regression.json"
    bad_path.write_text(json.dumps(bad_regression), encoding="utf-8")
    with pytest.raises(ValueError, match="omitted authored era"):
        CampaignResultSummary.load(bad_path)


def _paired_infantry_campaign_yaml(era_label: str, *, unit_type: str = "iraqi_republican_guard") -> str:
    return (
        "name: Paired Era Control\n"
        "date: '1917-07-01T08:00:00Z'\n"
        "duration_hours: 1.0\n"
        f"era: {era_label}\n"
        "terrain: {width_m: 2000, height_m: 2000, terrain_type: open_field}\n"
        "sides:\n"
        "  - side: blue\n"
        f"    units: [{{unit_type: {unit_type}, count: 2, position: [900, 1000]}}]\n"
        "  - side: red\n"
        f"    units: [{{unit_type: {unit_type}, count: 2, position: [1150, 1000]}}]\n"
        "victory_conditions:\n"
        "  - type: force_destroyed\n"
        "  - type: time_expired\n"
        "    params: {max_duration_s: 60}\n"
    )


@pytest.mark.test_evidence("behavioral_oracle")
def test_non_modern_campaign_vs_modern_control_gates_contract_fingerprints_and_outcome(tmp_path: Path) -> None:
    from stochastic_warfare.entities.base import UnitStatus
    from stochastic_warfare.simulation.loadout_builder import EquipmentMappingError

    loader = CampaignDataLoader()
    ww1_path = tmp_path / "paired_ww1.yaml"
    modern_path = tmp_path / "paired_modern.yaml"
    ww1_path.write_text(_paired_infantry_campaign_yaml("WW1"), encoding="utf-8")
    modern_path.write_text(_paired_infantry_campaign_yaml("modern"), encoding="utf-8")

    ww1_campaign = loader.load(ww1_path)
    modern_campaign = loader.load(modern_path)
    assert ww1_campaign.era == "ww1"
    assert modern_campaign.era == "modern"

    runner = CampaignRunner(
        CampaignRunnerConfig(
            data_dir=str(_DATA),
            engine_config=EngineConfig(max_ticks=15, snapshot_interval_ticks=1),
        ),
    )

    # 1. Prepared era gates, effective era contract, and config fingerprints differ by era.
    ww1_prepared = runner.prepare(ww1_campaign)
    modern_prepared = runner.prepare(modern_campaign)
    ww1_variant = ww1_prepared.variant("campaign-validation")
    modern_variant = modern_prepared.variant("campaign-validation")

    assert ww1_prepared.authored_registry_id == "ww1"
    assert modern_prepared.authored_registry_id == "modern"
    assert ww1_variant.era_config == era.WW1_ERA_CONFIG
    assert modern_variant.era_config == era.MODERN_ERA_CONFIG
    assert ww1_variant.era_config.disabled_modules == {"ew", "space", "gps", "thermal_sights", "data_links", "pgm"}
    assert ww1_variant.era_config.available_sensor_types == {"VISUAL", "PASSIVE_SONAR"}
    assert modern_variant.era_config.disabled_modules == set()
    assert modern_variant.era_config.available_sensor_types == set()
    assert (ww1_variant.era_runtime_contract.selected_registry_id, ww1_variant.era_runtime_contract.era) == (
        "ww1",
        era.Era.WW1,
    )
    assert (modern_variant.era_runtime_contract.selected_registry_id, modern_variant.era_runtime_contract.era) == (
        "modern",
        era.Era.MODERN,
    )
    assert ww1_prepared.source_fingerprint != modern_prepared.source_fingerprint
    assert ww1_variant.config_fingerprint != modern_variant.config_fingerprint

    # 2. Live production session constructs WW1 era engines only under WW1, never modern.
    ww1_session = runner.build_session(ww1_campaign, seed=115)
    modern_session = runner.build_session(modern_campaign, seed=115)
    for engine_attr in (
        "trench_engine",
        "barrage_engine",
        "gas_warfare_engine",
        "volley_fire_engine",
        "melee_engine",
    ):
        assert getattr(ww1_session.context, engine_attr) is not None, engine_attr
        assert getattr(modern_session.context, engine_attr) is None, engine_attr

    # 3. Era sensor/feature gates reject modern-only equipment under WW1 while modern control accepts it.
    for gated_unit in ("us_rifle_squad", "m1a2"):
        gated_ww1_path = tmp_path / f"gated_{gated_unit}_ww1.yaml"
        gated_modern_path = tmp_path / f"gated_{gated_unit}_modern.yaml"
        gated_ww1_path.write_text(_paired_infantry_campaign_yaml("WW1", unit_type=gated_unit), encoding="utf-8")
        gated_modern_path.write_text(_paired_infantry_campaign_yaml("modern", unit_type=gated_unit), encoding="utf-8")
        with pytest.raises(EquipmentMappingError, match="era"):
            runner.run(loader.load(gated_ww1_path), seed=115)
        gated_modern_result = runner.run(loader.load(gated_modern_path), seed=115)
        assert gated_modern_result.run_result is not None and gated_modern_result.run_result.authoritative

    # 4. Controlled production execution proves distinct combat routing and observable outcome.
    ww1_result = runner.run(ww1_campaign, seed=115)
    modern_result = runner.run(modern_campaign, seed=115)

    assert ww1_result.run_result is not None and ww1_result.run_result.authoritative
    assert modern_result.run_result is not None and modern_result.run_result.authoritative
    assert ww1_result.runtime_provenance is not None and modern_result.runtime_provenance is not None
    assert ww1_result.projection_provenance is not None and modern_result.projection_provenance is not None
    assert ww1_result.recorder is not None and modern_result.recorder is not None

    assert ww1_result.runtime_provenance.catalog_revision != modern_result.runtime_provenance.catalog_revision
    assert (
        ww1_result.projection_provenance.effective_config_fingerprint
        != modern_result.projection_provenance.effective_config_fingerprint
    )

    # WW1 routes infantry rifle fire through VolleyFireEngine (no per-shot AmmoExpendedEvent/HitEvent);
    # modern control runs direct-fire resolution with per-shot ammo/hit/destruction events.
    assert len(ww1_result.recorder.events_of_type("EngagementEvent")) > 0
    assert len(ww1_result.recorder.events_of_type("DamageEvent")) > 0
    assert len(ww1_result.recorder.events_of_type("UnitDisabledEvent")) > 0
    assert len(ww1_result.recorder.events_of_type("AmmoExpendedEvent")) == 0
    assert len(ww1_result.recorder.events_of_type("HitEvent")) == 0

    assert len(modern_result.recorder.events_of_type("AmmoExpendedEvent")) > 0
    assert len(modern_result.recorder.events_of_type("HitEvent")) > 0
    assert len(modern_result.recorder.events_of_type("UnitDestroyedEvent")) > 0

    ww1_destroyed = sum(
        1
        for units in ww1_result.final_units_by_side.values()
        for unit in units
        if unit.status is UnitStatus.DESTROYED
    )
    modern_destroyed = sum(
        1
        for units in modern_result.final_units_by_side.values()
        for unit in units
        if unit.status is UnitStatus.DESTROYED
    )
    assert ww1_destroyed == 0
    assert modern_destroyed == 4
    assert ww1_result.terminated_by == "time_expired"
    assert modern_result.terminated_by == "force_destroyed"
    assert ww1_result.ticks_executed != modern_result.ticks_executed
    assert ww1_result.duration_simulated_s != modern_result.duration_simulated_s
    assert ww1_result.victory_result.winning_side != modern_result.victory_result.winning_side

    # 5. Persisted v2 artifacts retain exact era provenance and deterministic replay matches byte-for-byte.
    ww1_summary_path = tmp_path / "ww1-summary.json"
    modern_summary_path = tmp_path / "modern-summary.json"
    ww1_result.save_summary(ww1_summary_path)
    modern_result.save_summary(modern_summary_path)

    loaded_ww1 = CampaignResultSummary.load(ww1_summary_path)
    loaded_modern = CampaignResultSummary.load(modern_summary_path)
    assert loaded_ww1.format == loaded_modern.format == "campaign-run-summary-v2"
    assert loaded_ww1.projection_provenance == ww1_result.projection_provenance
    assert loaded_modern.projection_provenance == modern_result.projection_provenance
    assert loaded_ww1.catalog_revision == ww1_result.runtime_provenance.catalog_revision
    assert loaded_modern.catalog_revision == modern_result.runtime_provenance.catalog_revision
    assert loaded_ww1.catalog_revision != loaded_modern.catalog_revision
    assert loaded_ww1.terminated_by == "time_expired" and loaded_modern.terminated_by == "force_destroyed"

    replay_result = runner.run(ww1_campaign, seed=115)
    replay_summary_path = tmp_path / "ww1-replay.json"
    replay_result.save_summary(replay_summary_path)
    assert replay_result.recorder is not None
    assert replay_result.recorder.get_state() == ww1_result.recorder.get_state()
    assert replay_summary_path.read_bytes() == ww1_summary_path.read_bytes()


@pytest.mark.parametrize(
    (
        "era_label",
        "normalized_era",
        "physical_era",
        "scenario_date",
        "blue_unit",
        "red_unit",
        "blue_commander",
        "red_commander",
        "separation_m",
        "expected_weapons",
        "expected_sensors",
        "expected_engines",
    ),
    [
        (
            "WW1",
            "ww1",
            era.Era.WW1,
            "1917-11-20T06:20:00Z",
            "british_infantry_platoon",
            "german_sturmtruppen",
            "haig_attritional",
            "ludendorff_storm",
            200,
            {"lee_enfield", "mills_bomb", "gewehr_98", "mp18"},
            {"binoculars_ww1"},
            ("trench_engine", "barrage_engine", "gas_warfare_engine", "volley_fire_engine", "melee_engine"),
        ),
        (
            "WW2",
            "ww2",
            era.Era.WW2,
            "1943-07-12T06:00:00Z",
            "t34_85",
            "panzer_iv_h",
            "operational_zhukov",
            "aggressive_patton",
            600,
            {"85mm_zis_s53", "dt_762mm", "kwk40_l48_75mm", "mg34_792mm"},
            {"mk1_eyeball_ww2"},
            ("naval_gunnery_engine", "convoy_engine", "strategic_bombing_engine"),
        ),
    ],
    ids=["ww1-native-catalog", "ww2-native-catalog"],
)
def test_non_modern_catalog_and_loadout_selection_vs_modern_control(
    tmp_path: Path,
    era_label: str,
    normalized_era: str,
    physical_era: era.Era,
    scenario_date: str,
    blue_unit: str,
    red_unit: str,
    blue_commander: str,
    red_commander: str,
    separation_m: int,
    expected_weapons: set[str],
    expected_sensors: set[str],
    expected_engines: tuple[str, ...],
) -> None:
    def write_source(filename: str, era_value: str) -> Path:
        path = tmp_path / filename
        path.write_text(
            f"name: Native {normalized_era} catalog test\n"
            f"date: '{scenario_date}'\n"
            "duration_hours: 1.0\n"
            f"era: {era_value}\n"
            "terrain: {width_m: 4000, height_m: 4000, terrain_type: open_field}\n"
            "sides:\n"
            "  - side: blue\n"
            f"    units: [{{unit_type: {blue_unit}, count: 2, position: [1800, 2000]}}]\n"
            f"    commander_profile: {blue_commander}\n"
            "  - side: red\n"
            f"    units: [{{unit_type: {red_unit}, count: 2, position: [{1800 + separation_m}, 2000]}}]\n"
            f"    commander_profile: {red_commander}\n"
            "victory_conditions:\n"
            "  - type: force_destroyed\n"
            "  - type: time_expired\n"
            "    params: {max_duration_s: 60}\n",
            encoding="utf-8",
        )
        return path

    loader = CampaignDataLoader()
    runner = CampaignRunner(
        CampaignRunnerConfig(
            data_dir=str(_DATA),
            engine_config=EngineConfig(max_ticks=15, snapshot_interval_ticks=1),
        ),
    )

    non_modern = loader.load(write_source(f"{normalized_era}.yaml", era_label))
    session = runner.build_session(non_modern, seed=115)
    for engine_attr in expected_engines:
        assert getattr(session.context, engine_attr) is not None, engine_attr

    result = runner.run(non_modern, seed=115)
    assert result.run_result is not None and result.run_result.authoritative
    assert result.runtime_provenance is not None and result.projection_provenance is not None
    assert result.recorder is not None and result.recorder.snapshots
    assert len(result.recorder.events_of_type("EngagementEvent")) > 0
    assert len(result.recorder.events_of_type("DamageEvent")) > 0

    snapshot_state = result.recorder.snapshots[0].state
    loaded_weapons = {
        weapon["weapon_id"]
        for states in snapshot_state["unit_weapon_states"].values()
        for weapon in states
    }
    loaded_sensors = {
        sensor["sensor_id"]
        for states in snapshot_state["unit_sensor_states"].values()
        for sensor in states
    }
    assert loaded_weapons == expected_weapons
    assert loaded_sensors == expected_sensors
    assert {a.commander_profile_id for a in result.runtime_provenance.initial_unit_assignments} == {
        blue_commander,
        red_commander,
    }
    assert (
        result.projection_provenance.authored_registry_id,
        result.projection_provenance.selected_registry_id,
        result.projection_provenance.resolved_era,
    ) == (normalized_era, normalized_era, physical_era)

    summary_path = tmp_path / f"{normalized_era}-summary.json"
    result.save_summary(summary_path)
    saved = CampaignResultSummary.load(summary_path)
    assert saved.projection_provenance == result.projection_provenance
    assert saved.catalog_revision == result.runtime_provenance.catalog_revision

    # Explicit modern control on the same non-modern roster/commanders must fail,
    # proving the era catalog overlay is never bypassed or silently replaced.
    modern_control = loader.load(write_source(f"{normalized_era}_as_modern.yaml", "modern"))
    with pytest.raises((KeyError, ValueError)):
        runner.run(modern_control, seed=115)


def test_custom_registered_non_modern_era_contract_and_outcome_via_factory_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(era, "_ERA_REGISTRY", era._ERA_REGISTRY.copy())
    era.register_era_config(
        "ww1-cadence-10s",
        era.EraConfig(
            era=era.Era.WW1,
            disabled_modules=set(era.WW1_ERA_CONFIG.disabled_modules),
            available_sensor_types=set(era.WW1_ERA_CONFIG.available_sensor_types),
            tick_resolution_overrides=era.EraTickResolutionOverrides(tactical_s=10.0),
            physics_overrides=era.EraPhysicsOverrides(repair_time_hours=8.0),
        ),
    )

    loader = CampaignDataLoader()
    custom_path = tmp_path / "custom_ww1.yaml"
    modern_path = tmp_path / "modern_ctrl.yaml"
    custom_path.write_text(_paired_infantry_campaign_yaml("WW1-CADENCE-10S"), encoding="utf-8")
    modern_path.write_text(_paired_infantry_campaign_yaml("modern"), encoding="utf-8")

    custom_campaign = loader.load(custom_path)
    modern_campaign = loader.load(modern_path)
    assert custom_campaign.era == "ww1-cadence-10s"

    runner = CampaignRunner(
        CampaignRunnerConfig(
            data_dir=str(_DATA),
            engine_config=EngineConfig(max_ticks=2, snapshot_interval_ticks=1),
        ),
    )
    custom_prepared = runner.prepare(custom_campaign)
    modern_prepared = runner.prepare(modern_campaign)
    custom_contract = custom_prepared.variant("campaign-validation").era_runtime_contract
    modern_contract = modern_prepared.variant("campaign-validation").era_runtime_contract

    assert (custom_contract.selected_registry_id, custom_contract.era) == ("ww1-cadence-10s", era.Era.WW1)
    assert (custom_contract.tactical_s, custom_contract.repair_time_hours) == (10.0, 8.0)
    assert (modern_contract.selected_registry_id, modern_contract.era) == ("modern", era.Era.MODERN)
    assert (modern_contract.tactical_s, modern_contract.repair_time_hours) == (5.0, 4.0)
    assert (
        custom_prepared.variant("campaign-validation").config_fingerprint
        != modern_prepared.variant("campaign-validation").config_fingerprint
    )

    custom_result = runner.run(custom_campaign, seed=115)
    modern_result = runner.run(modern_campaign, seed=115)
    assert custom_result.ticks_executed == 2
    assert custom_result.duration_simulated_s == 20.0
    assert modern_result.ticks_executed == 2
    assert modern_result.duration_simulated_s == 10.0
    assert custom_result.projection_provenance is not None
    assert (
        custom_result.projection_provenance.authored_registry_id,
        custom_result.projection_provenance.selected_registry_id,
        custom_result.projection_provenance.resolved_era,
    ) == ("ww1-cadence-10s", "ww1-cadence-10s", era.Era.WW1)

    # Mutating or removing the era registry after execution cannot alter the persisted summary.
    era.register_era_config("ww1-cadence-10s", era.get_era_config("modern"))
    summary_path = tmp_path / "custom-ww1-summary.json"
    custom_result.save_summary(summary_path)
    monkeypatch.setattr(era, "_ERA_REGISTRY", None)
    loaded = CampaignResultSummary.load(summary_path)
    assert loaded.projection_provenance == custom_result.projection_provenance
    assert loaded.duration_simulated_s == 20.0
    assert loaded.projection_provenance.resolved_era is era.Era.WW1


@pytest.mark.test_evidence("behavioral_oracle")
def test_non_modern_campaign_runner_checkpoint_continuation_and_era_mismatch_rejection(tmp_path: Path) -> None:
    loader = CampaignDataLoader()
    ww1_path = tmp_path / "ww1_ckpt.yaml"
    modern_path = tmp_path / "modern_ckpt.yaml"
    ww1_path.write_text(_paired_infantry_campaign_yaml("WW1"), encoding="utf-8")
    modern_path.write_text(_paired_infantry_campaign_yaml("modern"), encoding="utf-8")

    ww1_campaign = loader.load(ww1_path)
    modern_campaign = loader.load(modern_path)
    runner = CampaignRunner(
        CampaignRunnerConfig(
            data_dir=str(_DATA),
            engine_config=EngineConfig(max_ticks=15, snapshot_interval_ticks=1),
        ),
    )

    # 1. Advance active combat WW1 session to tick 8 (mid-engagement) and capture full checkpoint.
    control = runner.build_session(ww1_campaign, seed=115)
    assert control.recorder is not None
    control.recorder.start()
    for _ in range(8):
        assert control.step() is False
    assert control.context.clock.tick_count == 8
    engagements_at_t8 = len(control.recorder.events_of_type("EngagementEvent"))
    damage_at_t8 = len(control.recorder.events_of_type("DamageEvent"))
    assert engagements_at_t8 > 0
    assert damage_at_t8 > 0

    checkpoint_t8 = control.engine.checkpoint()
    parsed_ckpt = json.loads(checkpoint_t8)
    assert parsed_ckpt["context"]["era_runtime_contract"]["selected_registry_id"] == "ww1"
    assert parsed_ckpt["context"]["era_runtime_contract"]["era"] == "ww1"
    assert parsed_ckpt["context"]["era_config"]["era"] == "ww1"

    # 2. Continue uninterrupted control run to completion so live state mutates past tick 8.
    while not control.step():
        pass
    control_run = control.finalize()
    control_result = CampaignRunner.collect_result(control, control_run)
    assert control_result.ticks_executed == 12
    assert control_result.terminated_by == "time_expired"
    assert len(control.recorder.events_of_type("EngagementEvent")) > engagements_at_t8
    assert len(control.recorder.events_of_type("DamageEvent")) > damage_at_t8
    control_final_ckpt = control.engine.checkpoint()
    assert control_final_ckpt != checkpoint_t8

    # 3. Attempting to restore a WW1 checkpoint into an explicit modern session fails atomically.
    modern_session = runner.build_session(modern_campaign, seed=115)
    before_modern = modern_session.engine.checkpoint()
    with pytest.raises(ValueError, match="catalog_revision does not match"):
        modern_session.engine.restore(checkpoint_t8)
    assert modern_session.engine.checkpoint() == before_modern

    # 4. Restoring into a fresh WW1 session reproduces exact state, continuation, and v2 summary.
    resumed = runner.build_session(ww1_campaign, seed=115)
    assert resumed.recorder is not None
    resumed.recorder.start()
    assert resumed.context.clock.tick_count == 0
    resumed.engine.restore(checkpoint_t8)
    assert resumed.engine.checkpoint() == checkpoint_t8
    assert resumed.context.clock.tick_count == 8
    assert resumed.context.era_runtime_contract.selected_registry_id == "ww1"
    assert resumed.context.era_runtime_contract.era is era.Era.WW1

    while not resumed.step():
        pass
    resumed_run = resumed.finalize()
    resumed_result = CampaignRunner.collect_result(resumed, resumed_run)
    assert resumed.engine.checkpoint() == control_final_ckpt
    assert resumed.recorder.get_state()["events"] == control.recorder.get_state()["events"]
    assert json.dumps(resumed.recorder.get_state(), sort_keys=True) == json.dumps(
        control.recorder.get_state(),
        sort_keys=True,
    )
    assert resumed_result.ticks_executed == control_result.ticks_executed
    assert resumed_result.duration_simulated_s == control_result.duration_simulated_s
    assert resumed_result.terminated_by == control_result.terminated_by
    assert resumed_result.victory_result == control_result.victory_result
    assert resumed_result.projection_provenance == control_result.projection_provenance
    for side in ("blue", "red"):
        assert [
            (u.entity_id, u.status, u.position.easting, u.position.northing)
            for u in resumed_result.final_units_by_side[side]
        ] == [
            (u.entity_id, u.status, u.position.easting, u.position.northing)
            for u in control_result.final_units_by_side[side]
        ]

    control_summary = tmp_path / "control-summary.json"
    resumed_summary = tmp_path / "resumed-summary.json"
    control_result.save_summary(control_summary)
    resumed_result.save_summary(resumed_summary)
    assert resumed_summary.read_bytes() == control_summary.read_bytes()
