# Phase 127 — Validation Era Propagation Integrity

**Status:** Complete; ready for independent verification and coordinator landing of [REM-040](../remediation-backlog.md#rem-040-validation-campaign-conversion-silently-loses-era-identity) (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, and `mkdocs.yml` remain untouched in this worker slice and are updated by the coordinator at sequential phase landing).

## Contract and scope

The authoritative contract is [REM-040](../remediation-backlog.md#rem-040-validation-campaign-conversion-silently-loses-era-identity) and [Phase 127](../development-phases-block13.md#phase-127-validation-era-propagation-integrity), building on [Phase 114](phase-114.md) (`EraRuntimeContract`), [Era Override Execution](../specs/era-override-execution.md), and the preparatory Wave 0 baseline (`4f47565`, originally introduced in `b921e04`).

Wave 0 already introduced `HistoricalCampaign.era`, strict root-subset rejection in `CampaignDataLoader`, `CampaignRunner` validation/regression purpose separation, `CampaignResultSummary` v2, and `RuntimeSession.provenance().era_provenance`. However, Wave 0's tests exercised only inert `civilian_noncombatant` census scenarios (zero weapons, zero sensors, zero engagements, zero era-catalog differences, and zero combat outcome divergence), and three hardening gaps remained in the validation boundary:

1. **Omission/mutation fallback bypass in `HistoricalCampaign` (`campaign_data.py`):** discarding `"era"` or `"tick_duration_seconds"` from `model_fields_set` (or constructing via `model_construct` with empty `_fields_set`) caused `CampaignDataLoader.to_scenario_config()` and `model_dump()` to silently drop an authored non-null era (`"ww1"`) back to `"modern"` (or drop an authored uniform clock). Direct attribute edits to invalid `era` values (`None`, `""`, whitespace-padded strings, non-strings) or uppercase strings also bypassed `model_dump()`/`model_dump_json()` normalization.
2. **Unchecked runner config extras and mismatched summary provenance (`campaign_runner.py`, `campaign_result.py`):** `CampaignRunnerConfig` silently ignored unknown fields; `CampaignRunResult.save_summary()` did not verify that `projection_provenance` agreed with `runtime_provenance.era_provenance` or that `runtime_provenance`/`run_result` were authoritative; `CampaignResultSummary` did not reject an omitted-era (`authored_registry_id=None`) regression summary claiming a non-default `selected_registry_id` (e.g. `"ww1"`). Additionally, `CampaignRunner` had no public `prepare()` / `build_session()` / `collect_result()` boundary sharing the exact validation admission rules for checkpoint continuation.
3. **Missing non-modern vs explicit modern behavioral proof:** no production-path validation test proved era gates, era-specific engine construction, non-modern catalog/loadout/commander selection (`data/eras/ww1/`, `data/eras/ww2/`), custom registered non-modern `EraRuntimeContract` overlays, fingerprint separation, controlled combat/clock outcome differences relative to an explicit `modern` control, or active-combat checkpoint continuation through `CampaignRunner` + `SimulationRuntimeFactory`.

**Non-goals:** Phase 127 does not alter core simulation combat/detection math, scenario YAML files under `data/`, historical study verdicts or claim dispositions from [Phase 117](phase-117.md), or legacy quarantined `stochastic_warfare/legacy/validation/scenario_runner.py`.

## Initial red reproduction

Starting from clean `HEAD` `4f47565`, three targeted regression tests were added before any production edits and executed via:

```bash
uv run --no-sync pytest -q --tb=line \
  tests/validation/campaign/test_projection_contract.py::test_discarding_authored_era_or_clock_cannot_silently_fallback \
  tests/validation/campaign/test_runner.py::TestCampaignRunnerConfig::test_forbids_extra_fields \
  tests/integration/runtime/test_campaign_projection_provenance.py::test_mismatched_provenance_and_non_authoritative_summary_rejected
```

All three failed cleanly before the fixes (**3 failed in 2.63s**):

- `test_discarding_authored_era_or_clock_cannot_silently_fallback`: failed at `test_projection_contract.py:434` (`DID NOT RAISE <class 'ValueError'>`) because `to_scenario_config()` silently dropped `era="ww1"` to `"modern"` after `model_fields_set.discard("era")`.
- `TestCampaignRunnerConfig::test_forbids_extra_fields`: failed at `test_runner.py:116` (`DID NOT RAISE <class 'ValueError'>`) because `CampaignRunnerConfig` accepted unknown key `era_override`.
- `test_mismatched_provenance_and_non_authoritative_summary_rejected`: failed at `test_campaign_projection_provenance.py:387` (`DID NOT RAISE <class 'ValueError'>`) because `save_summary()` persisted a summary whose `projection_provenance` contradicted `runtime_provenance.era_provenance`.

## Implementation summary

- **`stochastic_warfare/validation/campaign_data.py`**
  - Added `HistoricalCampaign._check_projection_identity_edits()` called by both `_dump_authored_fields()` and `CampaignDataLoader.to_scenario_config()`. Rejects any non-null `era` or `tick_duration_seconds` absent from `model_fields_set` (closing `discard()` and `model_construct()` fallback to `"modern"`), validates authored `era` via `CampaignScenarioConfig._normalized_era_identifier` and `tick_duration_seconds` via `CampaignScenarioConfig._positive_uniform_duration`, and normalizes `"era"` in serialized dumps (respecting `exclude={"era"}`).
  - Added explicit `isinstance(campaign, HistoricalCampaign)` type guard in `CampaignDataLoader.to_scenario_config()`.
  - Preserved zero era-registry imports or lookups in `campaign_data.py`.
- **`stochastic_warfare/validation/campaign_runner.py`**
  - Set `model_config = ConfigDict(extra="forbid")` on `CampaignRunnerConfig`.
  - Exposed typed `CampaignRunner.variant_id`, `CampaignRunner.prepare(campaign)`, `CampaignRunner.build_session(campaign, seed=None)`, and `CampaignRunner.collect_result(session, run_result)` so one-shot runs and checkpoint-continuation workflows share one strict `CampaignDataLoader.to_scenario_config` -> explicit-era validation gate -> `SimulationRuntimeFactory.prepare_config` admission path.
  - Hardened `CampaignRunResult.save_summary()` to reject non-authoritative `runtime_provenance`, non-authoritative `run_result`, and any disagreement in `(authored_registry_id, selected_registry_id, resolved_era)` between `projection_provenance` and `runtime_provenance.era_provenance` before writing bytes.
- **`stochastic_warfare/validation/campaign_result.py`**
  - Hardened `CampaignResultSummary._check_recorded_ids()` to reject an omitted-era (`authored_registry_id=None`) regression summary whose `selected_registry_id != "modern"`, keeping `CampaignResultSummary.load()` strictly offline without consulting `_ERA_REGISTRY`.
- **Behavioral tests**
  - `tests/validation/campaign/test_projection_contract.py`: added `test_discarding_authored_era_or_clock_cannot_silently_fallback`, `test_validation_projection_never_consults_era_registry` (disables `era._ERA_REGISTRY = None` during load/projection and verifies resolution occurs exclusively in `SimulationRuntimeFactory`), and `test_shipped_non_modern_historical_campaigns_preserve_era_through_factory` (verifies shipped `data/eras/ww2/scenarios/kursk/scenario.yaml` and `data/eras/ww1/scenarios/cambrai/scenario.yaml` match direct `SimulationRuntimeFactory.prepare()` identically).
  - `tests/validation/campaign/test_runner.py`: added `TestCampaignRunnerConfig::test_forbids_extra_fields`.
  - `tests/integration/runtime/test_campaign_projection_provenance.py`: added `test_mismatched_provenance_and_non_authoritative_summary_rejected`, `test_non_modern_campaign_vs_modern_control_gates_contract_fingerprints_and_outcome`, `test_non_modern_catalog_and_loadout_selection_vs_modern_control` (WW1 and WW2 native catalogs vs modern control), `test_custom_registered_non_modern_era_contract_and_outcome_via_factory_only`, and `test_non_modern_campaign_runner_checkpoint_continuation_and_era_mismatch_rejection`.

## Completion Evidence Matrix

| Stage | Status | Production-path evidence |
| --- | --- | --- |
| Declared | **Yes** | `HistoricalCampaign.era`, strict root-subset schema (`_PRESERVED` + `_REJECTED`), `CampaignRunnerConfig(extra="forbid")`, `CampaignProjectionProvenance`, and `CampaignResultSummary` v2 reject invalid/null/whitespace/non-string eras, unsupported roots, `roe_level`, omitted-era bypasses, and forged/mismatched summaries (`test_projection_contract.py`, `test_nested_projection.py`, `test_data.py`, `test_runner.py`, `test_mismatched_provenance_and_non_authoritative_summary_rejected`). |
| Loaded | **Yes** | `CampaignDataLoader().load()` -> `to_scenario_config()` preserves exact normalized `era` and all supported production fields without touching `_ERA_REGISTRY` (`test_validation_projection_never_consults_era_registry`); shipped WW2 Kursk and WW1 Cambrai YAML campaigns produce identical prepared `authored_registry_id`, `era_config`, `era_runtime_contract`, and `config_fingerprint` as direct `SimulationRuntimeFactory.prepare()` (`test_shipped_non_modern_historical_campaigns_preserve_era_through_factory`). |
| Wired | **Yes** | `CampaignRunner.prepare()` / `build_session()` / `run()` resolve era exclusively through `SimulationRuntimeFactory.prepare_config` -> `PreparedScenario.build` -> `RuntimeSession` -> `ScenarioLoader` -> `RuntimeLoadoutBuilder` / `SimulationEngine`, constructing WW1/WW2 era engines, applying era sensor/feature gates, and overlaying `data/eras/{ww1,ww2}/` catalogs (`test_non_modern_campaign_vs_modern_control_gates_contract_fingerprints_and_outcome`, `test_non_modern_catalog_and_loadout_selection_vs_modern_control`, `test_custom_registered_non_modern_era_contract_and_outcome_via_factory_only`). |
| Enabled | **N/A** | Exact source era identity is mandatory across every validation conversion; silently toggling or falling back to `modern` is never a supported mode (per REM-040 and Phase 127 exit criteria). Absent era is explicitly rejected in validation mode and segregated under `purpose="regression"` (`authored_registry_id=None`, `variant_id="campaign-regression"`). |
| Exercised | **Yes** | Production `CampaignRunner` executes active-combat WW1 (`iraqi_republican_guard` paired control, native `british_infantry_platoon` vs `german_sturmtruppen` with `haig_attritional`/`ludendorff_storm`), WW2 (native `t34_85` vs `panzer_iv_h` with `operational_zhukov`/`aggressive_patton`), and custom registered `ww1-cadence-10s` campaigns, plus era-gate rejection controls (`us_rifle_squad` NVG and `m1a2` thermal/data-links rejected under WW1 and accepted under explicit `modern`). |
| Outcome-affecting | **Yes** | On identical paired YAML (`iraqi_republican_guard` 2v2 at 250 m, seed 115), `era: WW1` routes rifle combat through `VolleyFireEngine` (`EngagementEvent`, `DamageEvent`, `UnitDisabledEvent`, 0 `AmmoExpendedEvent`/destroyed, natural `time_expired` at 12 ticks / 60.0 s, `draw`), whereas explicit `era: modern` executes direct-fire resolution (`AmmoExpendedEvent`, `HitEvent`, 4 destroyed, `force_destroyed` at 2 ticks / 10.0 s, `red`) with distinct `projected_source_fingerprint`, `effective_config_fingerprint`, and `catalog_revision`. Custom `ww1-cadence-10s` (`tactical_s=10.0`, `repair_time_hours=8.0`) advances 20.0 s in 2 ticks vs modern control's 10.0 s. Native WW1/WW2 catalogs succeed with era weapons/sensors/commanders and fail explicitly under `era: modern`. |
| Persisted/exposed | **Yes** | `CampaignResultSummary` v2 (`save_summary` / `CampaignResultSummary.load`) atomically persists and reloads exact `catalog_revision`, `projected_source_fingerprint`, `effective_config_fingerprint`, `variant_id`, `authored_registry_id`, `selected_registry_id`, and `resolved_era` offline (verified with `_ERA_REGISTRY = None` after post-run registry mutation) and rejects mismatched or non-authoritative provenance. Active-combat WW1 checkpoint at tick 8 (mid-engagement) rejects cross-era restore into a modern session atomically and continues on a fresh WW1 `CampaignRunner.build_session` to byte-identical final checkpoint, recorder state, unit states, and v2 summary (`test_non_modern_campaign_runner_checkpoint_continuation_and_era_mismatch_rejection`). |

## Review gates

- **`$validate-conventions`:** Pattern scan (`rg`) over `campaign_data.py`, `campaign_runner.py`, and `campaign_result.py` found zero Python `random` / global `np.random`, zero wall-clock simulation logic, zero `print()`, zero `get_era_config` / `_ERA_REGISTRY` lookups, strict Pydantic `extra="forbid"` configs, and complete type annotations on all new public APIs. Verdict: **CLEAN**.
- **`$simplify`:** Diff review caught one subtle serialization edge case in `HistoricalCampaign._dump_authored_fields`: normalizing `data["era"] = normalized_era` without checking `"era" in data` would have re-injected `"era"` when a caller passed `model_dump(exclude={"era"})`. Fixed to guard with `if normalized_era is not None and "era" in data:` and covered in `test_discarding_authored_era_or_clock_cannot_silently_fallback`. Verdict: **READY AFTER IN-SCOPE FIXES**.
- **`$validate-data` / `$evaluate-scenarios` / `$profile` / `$research-military` / `$research-models` / `$backtest`:** **N/A** — Phase 127 modifies only validation projection/runner/summary Python modules and tests; zero YAML catalog/scenario files under `data/`, zero simulation physics/combat/detection models, zero hot-loop simulation ticks, and zero historical claims or envelopes were altered.
- **`$update-docs` / `$cross-doc-audit`:** Authored `docs/devlog/phase-127.md`; verified zero broken internal links via strict MkDocs and `scripts/validate_docs_links.py`. Closed Phase 114 / Phase 117 specs remain immutable historical records. Shared registries (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`) are intentionally untouched in this worker slice and handed to the coordinator for atomic landing.

## Verification commands and results

All commands ran in the locked `uv` environment (`uv sync --locked --extra dev --extra api --extra terrain --extra mcp --extra docs`) on the finalized Phase 127 code:

```bash
uv run --no-sync pytest -q --tb=short \
  tests/validation/campaign/test_projection_contract.py \
  tests/validation/campaign/test_nested_projection.py \
  tests/validation/campaign/test_data.py \
  tests/validation/campaign/test_metrics.py \
  tests/validation/campaign/test_runner.py \
  tests/validation/scenarios/test_ww2_scenarios.py \
  tests/api/test_morale_exposure.py
# 210 passed, 12 deselected in 17.29s (0 failed, 0 skipped, 0 warnings)

uv run --no-sync pytest -q --tb=short \
  tests/integration/runtime/test_campaign_projection_provenance.py \
  tests/integration/runtime/test_validation_era_continuation.py
# 23 passed in 92.74s (0 failed, 0 skipped, 0 warnings)

uv run --no-sync pytest -q --tb=short -m slow \
  tests/validation/campaign/test_runner.py
# 12 passed, 15 deselected in 28.68s (0 failed, 0 skipped, 0 warnings)

uv run --no-sync ruff check \
  stochastic_warfare/validation/campaign_data.py \
  stochastic_warfare/validation/campaign_runner.py \
  stochastic_warfare/validation/campaign_result.py \
  tests/validation/campaign/test_projection_contract.py \
  tests/validation/campaign/test_runner.py \
  tests/integration/runtime/test_campaign_projection_provenance.py
# All checks passed!

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (585 annotated_definitions, 509 annotation_scopes, 155 behavioral_oracle, 376 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase127-docs-site
# exit 0; Documentation built in 3.24s (zero warnings/errors; standard Material/MkDocs-2.0 info banner only)

git diff --check
# exit 0 (clean)
```

**Exclusions and limits:** The six repository-wide disjoint partitions (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend tests/build, `scripts/validate_scenario_data.py` (no `data/` files changed), and historical outcome-envelope studies were not executed in this bounded worker slice and remain for coordinator/CI integration gates. No historical accuracy or predictive validation claim is made; Phase 127 proves only exact era-identity preservation, resolution authority, gating, catalog selection, outcome sensitivity, artifact provenance, and checkpoint continuation across the validation campaign boundary.

## Postmortem

**Verdict: PASS — accept Phase 127 / REM-040** (pending independent verifier review and coordinator landing of shared registry entries).

| Dimension | Verdict |
| --- | --- |
| Scope | **On target.** Hardened all remaining era/clock omission, runner-config, and summary-provenance gaps in `campaign_data.py`, `campaign_runner.py`, and `campaign_result.py`, and delivered full production-path non-modern vs explicit modern control behavioral proofs and active-combat checkpoint continuation. |
| Quality | **High.** Fail-closed Pydantic validation, zero validation-owned era registry lookups, atomic summary writes with authoritative/era-agreement guards, single `CampaignRunner` admission path shared across preparation/sessions/runs, and clean `$validate-conventions` and `$simplify` reviews. |
| Integration | **Fully proven for REM-040.** Every applicable Completion Evidence Matrix stage (`D, L, W, X, O, P`; `E=N/A`) has real production-factory behavioral evidence, negative controls, deterministic replay, offline summary reload, and active-combat checkpoint continuation. |
| New deficits | **None.** No new production defects were surfaced. |
| Validation | **245 passed, 0 failed, 0 skipped, 0 warnings** across the three focused pytest runs (`210` + `23` + `12`), plus clean `ruff check`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, and `git diff --check`. Repository-wide partitions and unrelated surfaces are explicitly recorded as exclusions above. |
| Action items | Independent verification by `@verifier-w1`, followed by coordinator landing and shared-registry updates in `docs/remediation-backlog.md` (close REM-040 with `D=Yes, L=Yes, W=Yes, E=N/A, X=Yes, O=Yes, P=Yes` and link to `devlog/phase-127.md#postmortem`), `docs/development-phases-block13.md` (mark Phase 127 **Complete**), `docs/devlog/index.md` (add Phase 127 row), and `mkdocs.yml` (add `devlog/phase-127.md` nav entry). |
