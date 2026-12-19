"""Engine checkpoint admission uses the resolved catalog, not just active loadouts."""

import copy
import json
from pathlib import Path

import pytest

from stochastic_warfare.simulation.recorder import SimulationRecorder
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from tests.catalog_fixture_support import copy_public_catalog
from tests.conftest import downgrade_movement_diagnostics_to_legacy_inline

_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.test_evidence("behavioral_oracle")
def test_checkpoint_catalog_binding_and_legacy_evidence(tmp_path: Path) -> None:
    data = tmp_path / "catalog"
    copy_public_catalog(_ROOT / "data", data)
    path = data / "scenarios/test_campaign/scenario.yaml"

    def prepare() -> object:
        return SimulationRuntimeFactory().prepare(path, data, [AnalysisVariant(variant_id="catalog_test")])

    prepared = prepare()
    donor, target = (prepared.build("catalog_test", seed=40, max_ticks=2) for _ in range(2))
    assert not donor.step()
    cut = donor.engine.checkpoint()
    state = json.loads(cut)
    revision = donor.provenance().catalog_revision
    assert state["checkpoint_version"] == 120 and state["catalog_revision"] == revision
    assert target.engine.catalog_revision == revision
    initial = target.engine.checkpoint()

    def reject(engine, payload, *, sidecar=None) -> None:
        before = engine.checkpoint()
        with pytest.raises(ValueError, match="catalog"):
            engine.restore(json.dumps(payload).encode(), legacy_catalog_revision=sidecar)
        assert engine.checkpoint() == before

    missing = {key: value for key, value in state.items() if key != "catalog_revision"}
    for bad in (None, False, 17, revision.upper(), revision[:-1], "g" * 64, "0" * 64):
        reject(target.engine, state | {"catalog_revision": bad})
    reject(target.engine, missing)
    reject(target.engine, missing, sidecar=revision)
    reject(target.engine, state, sidecar=revision)
    legacy = copy.deepcopy(missing) | {"checkpoint_version": 118}
    downgrade_movement_diagnostics_to_legacy_inline(
        legacy["context"]["movement_diagnostics"],
    )
    assert sorted(legacy.keys()) == [
        "battle",
        "campaign",
        "checkpoint_version",
        "context",
        "last_ato_day",
        "last_victory",
        "resolution",
        "victory",
    ]
    reject(target.engine, legacy)
    reject(target.engine, legacy, sidecar="0" * 64)
    reject(target.engine, legacy | {"catalog_revision": revision}, sidecar=revision)
    reject(target.engine, {k: v for k, v in legacy.items() if k != "checkpoint_version"})
    assert target.engine.checkpoint() == initial
    target.engine.restore(json.dumps(legacy).encode(), legacy_catalog_revision=revision)
    assert target.engine.checkpoint() == cut
    # Continuation after migrating a digestless format-118 checkpoint matches donor.
    assert donor.step() == target.step()
    assert target.engine.checkpoint() == donor.engine.checkpoint()

    supply = data / "logistics/supply_items/class_i.yaml"
    orig = supply.read_bytes()
    assert orig.count(b'"Potable Water (liter)"') == 1
    replacement = orig.replace(b'"Potable Water (liter)"', b'"Drinking water (liter)"')

    # A recorder gets the loaded context, but must not redefine the catalog
    # that the production loader just validated. No prepared files change.
    external = tmp_path / "changed-water.yaml"
    external.write_bytes(replacement)

    def change_catalog(context):
        context.supply_item_loader.load_definition(external)
        return SimulationRecorder(context.event_bus)

    with pytest.raises(ValueError, match="catalog changed during recorder construction"):
        prepared.build("catalog_test", seed=40, max_ticks=2, recorder_factory=change_catalog)
    assert supply.read_bytes() == orig

    supply.write_bytes(replacement)
    other = prepare().build("catalog_test", seed=40, max_ticks=2)
    assert other.provenance().catalog_revision != revision
    assert other.context.loadout_builder.fingerprint() == donor.context.loadout_builder.fingerprint()
    reject(other.engine, state)
    reject(other.engine, legacy, sidecar=revision)

    # A loader can change in memory after construction. Neither capture,
    # restore, nor provenance may use the stale build-time digest in that case.
    target.context.supply_item_loader.load_definition(supply)
    with pytest.raises(ValueError, match="catalog changed"):
        target.provenance()
    with pytest.raises(ValueError, match="catalog changed"):
        target.engine.checkpoint()
    with pytest.raises(ValueError, match="catalog changed"):
        target.engine.set_state(state)
    supply.write_bytes(orig)
    target.context.supply_item_loader.load_definition(supply)
    assert target.engine.checkpoint() == donor.engine.checkpoint()


@pytest.mark.test_evidence("behavioral_oracle")
def test_legacy_checkpoint_rejects_nonempty_escalation_config(tmp_path: Path) -> None:
    import yaml

    data = tmp_path / "catalog"
    copy_public_catalog(_ROOT / "data", data)
    path = data / "scenarios/test_campaign/scenario.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["escalation_config"] = {"cooldown_s": 1800}
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    prepared = SimulationRuntimeFactory().prepare(
        path, data, [AnalysisVariant(variant_id="esc_legacy")],
    )
    donor, target = (prepared.build("esc_legacy", seed=40, max_ticks=2) for _ in range(2))
    assert not donor.step()
    cut = donor.engine.checkpoint()
    state = json.loads(cut)
    revision = donor.provenance().catalog_revision
    legacy = copy.deepcopy(
        {k: v for k, v in state.items() if k != "catalog_revision"}
    ) | {"checkpoint_version": 118}
    downgrade_movement_diagnostics_to_legacy_inline(
        legacy["context"]["movement_diagnostics"],
    )
    before = target.engine.checkpoint()

    with pytest.raises(ValueError, match="escalation_config"):
        target.engine.restore(json.dumps(legacy).encode(), legacy_catalog_revision=revision)
    assert target.engine.checkpoint() == before

    # Current format-119 checkpoints with escalation_config still restore cleanly.
    target.engine.restore(cut)
    assert target.engine.checkpoint() == cut
