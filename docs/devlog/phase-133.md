# Phase 133: Active Deception Checkpoint & FOW Integrity (REM-046)

- **Status**: Complete (implemented and verified on share worktree starting from `4b290a5`; shared registry updates listed for coordinator landing)
- **Remediation closed**: REM-046 (`docs/remediation-backlog.md`, Block 17)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`, strictly compatible inside `fog_of_war` `TYPED_ATOMIC` payload)

---

## 1. Objective and Contract

Prior to Phase 133, `FogOfWarManager` owned a live `DeceptionEngine` whose production battle path deployed, degraded, and counted decoys, yet checkpointing failed closed (`REM-046`) because:

1. `Decoy.get_state()` omitted its `SignatureProfile`, and `DeceptionEngine.set_state()` reconstructed a semantically empty proxy (`SignatureProfile(profile_id="", unit_type="")`) instead of persisting complete 5-domain signatures;
2. `DeceptionEngine.get_state()` serialized a duplicate `"rng_state"` mirror and `DeceptionEngine.set_state()` mutated `self._rng.bit_generator.state` directly, creating a second commit-order `DETECTION` RNG authority alongside `RNGManager`;
3. `FogOfWarManager.validate_checkpoint_boundary()` rejected any active decoy, inactive decoy, or nonzero decoy counter during capture and restore; and
4. `DefaultBattleOODAExecutor` (`battle_ooda_executor.py`) hardcoded `echelon=5` (`COMPANY`) when calling `evaluate_deception_opportunity` (which requires `BATTALION` = `6+`) and omitted logical `deploy_time` when deploying phantom decoys.

Phase 133 closes REM-046 with the following contract:

- **Immutable complete `SignatureProfile` serialization**: `VisualSignature`, `ThermalSignature`, `RadarSignature`, `AcousticSignature`, `EMSignature`, and `SignatureProfile` in `stochastic_warfare/detection/signatures.py` are frozen (`ConfigDict(frozen=True)`) with `Field(default_factory=...)` sub-models and strict canonical `to_state()` / `from_state()` / `validate_signature_profile()` helpers enforcing exact key topologies, non-empty trimmed identifiers, strict types (rejecting booleans as numbers and integers as `emitting`), finite values, and physical bounds across all 5 domains.
- **Canonical `Decoy` & atomic `DeceptionEngine` without duplicate RNG**: `stochastic_warfare/detection/deception.py` persists exact 8-key `Decoy` state (`decoy_id`, 3D ENU `position`, `deception_type`, complete `signature`, `effectiveness`, `active`, `deploy_time`, `degradation_rate`), enforces canonical `decoy-NNNN` IDs and monotonic `decoy_counter >= max_ordinal`, rejects `active=True` with `effectiveness <= 0` and future `deploy_time > checkpoint_elapsed_s`, and eliminates `"rng_state"` from `DeceptionEngine.get_state()` / `stage_state()` / `commit_state()` so `RNGManager` remains the sole `DETECTION` RNG authority (cross-validated via `FogOfWarManager.validate_runtime_bindings()` and `validate_internal_bindings()`). `DeceptionEngine` stages an owner-bound, double-fingerprinted (structure + content) `DeceptionRestorePlan` whose commit publishes via non-throwing bounded swaps.
- **Staged atomic v119 `FogOfWarManager` checkpointing**: `stochastic_warfare/detection/fog_of_war.py` replaces the `REM-046` fail-closed guard with strict `"deception"` persistence inside the existing v119 `TYPED_ATOMIC` payload (preserving `_CHECKPOINT_VERSION == 119` and keeping the `REM-036` COP/data-link guard completely intact), checks decoy-vs-roster ID disjointness, stages and verifies `DeceptionRestorePlan` before the point-of-no-return RNG commit, and rolls back atomically on any corrupt, foreign, mutated, non-monotonic, or duplicate-RNG deception payload. `stochastic_warfare/simulation/context_checkpoint.py` and `fog_of_war.py` fail closed on retained deception state in disabled-FOW (`enable_fog_of_war=False`) and versionless legacy checkpoints.
- **Production stratagem decoy deployment**: `stochastic_warfare/simulation/battle_ooda_executor.py` reads the commander's registered OODA `echelon_level` via the public `OODALoopEngine.get_state()` API for `evaluate_deception_opportunity`, validates `deception_phantom_count` as a non-negative non-boolean integer, and passes authoritative logical `deploy_time = float(ctx.clock.elapsed.total_seconds())` into `FogOfWarManager.deploy_decoy(...)`.
- **Explicit unsupported scan-consumption boundary**: Per `docs/remediation-backlog.md` (`REM-046` Required proof), normal production `BattleManager` FOW sensor scans (`update_with_receipt`) do not inject active decoys as false targets into `SideWorldView.contacts` or `ObserverDetectionWitness`, which remain strictly hostile staged-roster targets. Production active decoys are deployed by OODA stratagems, degraded/inactivated every battle tick (`update_decoys(dt)`), and consumed by OODA `OBSERVE` situation assessments (`enemy_power` inflation affecting `SituationAssessment.force_ratio`). This boundary is documented explicitly in `docs/specs/fog-of-war-contact-continuation.md` and proved by behavioral tests rather than papered over.

---

## 2. Production Red-to-Green Evidence

### Before Phase 133 (`4b290a5` baseline)
Running the direct pre-edit diagnostic against `4b290a5` reproduced all four defects:
- `Decoy.get_state()` keys were `['active', 'deception_type', 'decoy_id', 'degradation_rate', 'deploy_time', 'effectiveness', 'position']` (`has signature? False`); restoring rebuilt an empty proxy `SignatureProfile(profile_id="", unit_type="", radar.rcs_frontal_m2=1.0)`.
- `DeceptionEngine.get_state()` keys were `['decoy_counter', 'decoys', 'rng_state']` (`duplicates rng_state? True`); `DeceptionEngine.set_state()` mutated the target generator's bit-generator state (`mutated rng2? True`).
- `FogOfWarManager.get_state()` raised `ValueError: Fog-of-war checkpointing with retained deception state is unsupported (REM-046)` on any active decoy, inactive decoy, or nonzero counter.
- `battle_ooda_executor.py` hardcoded `echelon=5` in `evaluate_deception_opportunity` (below `StratagemType.DECEPTION`'s Battalion `6` requirement) and deployed decoys with `deploy_time=0.0`.

### After Phase 133
Running a factory-built production FOW+C2 scenario (`SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`, `m1a2` vs `t72m`, catalog `sincgars_vhf` comms, Battalion OODA commander, `enable_fog_of_war=True`, `enable_c2_friction=True`, `deception_phantom_count=3`, seed `133100`):
- Tick 106 (`elapsed=1060.0s`): real OODA `DECIDE` -> `StratagemActivatedEvent(stratagem_type='DECEPTION')` deploys `decoy-0001`, `decoy-0002`, `decoy-0003` with `deploy_time=1060.0`, complete immutable `SignatureProfile`s, and `decoy_counter=3`; battle tick step 7c degrades them immediately to `effectiveness=0.9`.
- Subsequent OODA `OBSERVE` inflates `enemy_power` from `2.0` to `5.0`, observably lowering `SituationAssessment.force_ratio` to `<= 0.4` versus all four disabled controls (`enable_fog_of_war=False`, `enable_c2_friction=False`, `deception_phantom_count=0`, and `EchelonLevel.COMPANY == 5`).
- Ten subsequent ticks degrade all three decoys through `update_decoys(dt)` to `effectiveness=0.0`, `active=False` (retained inactive).
- Fresh and in-place v119 restores match the uninterrupted control identically across `fog_of_war` (including custom 5-domain `SignatureProfile`, inactive decoys, removed decoys with `decoy_counter > max_ordinal`, and next-ID allocation), `RNGManager`, `SimulationRecorder`, and normalized engine checkpoints.

---

## 3. Implementation Summary

### Files Modified / Added (12 files, strictly within Phase 133 ownership)
- **Production simulation & detection (5)**:
  - `stochastic_warfare/detection/signatures.py`: froze `VisualSignature`, `ThermalSignature`, `RadarSignature`, `AcousticSignature`, `EMSignature`, and `SignatureProfile` (`ConfigDict(frozen=True)`, `Field(default_factory=...)`); added `signature_profile_to_state()`, `signature_profile_from_state()`, `validate_signature_profile()`, and `SignatureProfile.to_state()` / `from_state()`.
  - `stochastic_warfare/detection/deception.py`: added canonical ID helpers (`format_decoy_id`, `validate_decoy_id`), shared `_validate_decoy_fields`, strict `Decoy.validate()` / `get_state()` / `from_state()` / `set_state()` with complete `SignatureProfile` persistence, frozen owner-bound double-fingerprinted `DeceptionRestorePlan`, and `DeceptionEngine.stage_state()` / `_prepare_commit_state()` / `_commit_prevalidated_state()` / `commit_state()` / `all_decoys()` / `decoy_counter` with zero `"rng_state"` duplication and atomic validation before counter increments.
  - `stochastic_warfare/detection/fog_of_war.py`: removed the `REM-046` guard while keeping the `REM-036` COP/data-link guard intact; wired `"deception"` into `_capture_checkpoint_state()`, `stage_state()` (modern 8-key v119 + pristine-only versionless legacy guard + roster ID disjointness check), `FogOfWarRestorePlan` (content & raw structure fingerprints), and atomic `commit_state()` (prepare before RNG commit, bounded swap after); forwarded `degradation_rate`/`deploy_time` on `deploy_decoy()` and exposed `get_all_decoys()` / `remove_decoy()`.
  - `stochastic_warfare/simulation/battle_ooda_executor.py`: read registered commander `echelon_level` via public `ctx.ooda_engine.get_state()` for `evaluate_deception_opportunity`, strictly validated `deception_phantom_count`, and passed logical `deploy_time=float(ctx.clock.elapsed.total_seconds())` into `deploy_decoy()`.
  - `stochastic_warfare/simulation/context_checkpoint.py`: extended `_validate_fow_targeting_bindings()` to reject retained decoys or nonzero `decoy_counter` whenever `expected_fog_of_war_enabled` is `False` (both capture and restore).
- **Tests (5)**:
  - Added `tests/integration/checkpoint/test_fog_of_war_deception_continuation.py` (29 production-path tests through `SimulationRuntimeFactory` / `SimulationEngine` covering stratagem deployment, degradation/inactivation, assessment inflation, 4 disabled controls, explicit unsupported scan-consumption boundary, fresh & in-place v119 continuation with custom 5-domain signatures and monotonic counter > max_ordinal, 24-case atomic corruption/rollback/retry matrix, disabled-FOW and versionless rejection, detached `DeceptionEngine._rng` and `REM-036` COP guard enforcement, and same-seed deterministic replay).
  - Expanded `tests/unit/detection/test_signatures.py` (immutability, all-catalog state round-trip, 14-case corruption rejection matrix).
  - Expanded `tests/unit/detection/test_deception.py` (complete signature round-trip, atomic `Decoy.set_state` rejection, duplicate-`rng_state` rejection, non-mutation of `DETECTION` RNG, monotonic counter/canonical ID/ordering checks, foreign/mutated restore plans, failed-deploy counter preservation).
  - Updated `tests/unit/detection/test_contact_state.py` (8-key FOW envelope, active/inactive/counter-only deception round-trip, target-only deception replacement, deception restore-plan mutation checks, intact `REM-036` COP rejection).
  - Updated `tests/integration/checkpoint/test_fog_of_war_contacts.py` (versionless legacy pristine deception check, intact `REM-036` COP guard, production target-only deception replacement).
- **Documentation (2)**:
  - Updated `docs/specs/fog-of-war-contact-continuation.md` (Phase 133 v119 deception persistence contract, single `DETECTION` RNG authority, explicit unsupported FOW scan-consumption boundary, intact `REM-036` boundary).
  - Authored `docs/devlog/phase-133.md`.

---

## 4. Scenario Evaluation Comparison (`$evaluate-scenarios`)

All 5 representative FOW-enabled scenarios (including FOW+C2 friction scenarios `suwalki_gap` and `calibration_urban_cbrn`) were evaluated via `scripts/evaluate_scenarios.py --seed 42 --no-details` on clean baseline `4b290a5` (`/tmp/phase133-baseline/*.json`) and after Phase 133 (`/tmp/phase133-after/*.json`):

| Scenario | Ticks | Casualties | Engagements | Moved | Issues | Semantic Fields Checked | Delta vs `4b290a5` |
|---|---:|---:|---:|---:|---:|---:|---|
| `suwalki_gap` | 51 | 16 | 65 | 13/39 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `taiwan_strait` | 49 | 11 | 24 | 14/32 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `calibration_urban_cbrn` | 82 | 3 | 32 | 14/14 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `calibration_air_ground` | 120 | 10 | 14 | 14/16 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `bekaa_valley_1982` | 46 | 8 | 48 | 46/65 | 0 | 39 | **Exact match** (`UNCHANGED`) |

All 5 scenarios matched on 39/39 non-timing semantic fields with zero regressions and zero new issues. Evaluator exclusions (`test_campaign*`, `benchmark_*`) and unrun slower catalog scenarios (`korean_peninsula`, `gulf_war_ew_1991`) are noted explicitly below.

---

## 5. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Consolidated duplicated 8-field live/serialized decoy validation in `deception.py` into one shared `_validate_decoy_fields(...)` helper and removed redundant `deception_type` coercion in `FogOfWarManager.deploy_decoy()` so `DeceptionEngine.deploy_decoy()` is the single validation boundary. Verdict: **READY AFTER IN-SCOPE FIXES** (revalidated across all suites).
- **`$validate-conventions`**: Static scan across all modified production Python files confirmed zero Python `random`, zero module-level `np.random` or hidden generator construction, zero wall-clock calls, zero `print()`, strict type hints, and `tests/contracts/serialization/` (12/12 passed, including `test_battle_executor_boundaries.py` confirming zero private attribute reach-through or dynamic `hasattr` discovery in `battle_ooda_executor.py`). `ruff check` passed with zero issues. Verdict: **CLEAN**.
- **`$audit-determinism`**: Verified `RNGManager` is the sole `DETECTION` RNG authority (`DeceptionEngine` neither serializes `"rng_state"` nor mutates `self._rng.bit_generator.state`; `validate_runtime_bindings()` enforces exact shared `DETECTION` generator identity; decoy placement in `battle_ooda_executor.py` draws deterministically from `ModuleId.C2`; `active_decoys()`, `all_decoys()`, `update_decoys()`, and `get_state()` iterate in canonical sorted key order). Behavioral same-seed replay and fresh/in-place continuation proved exact equality across `fog_of_war`, `deception`, `RNGManager`, `clock`, `units`, `battle`, `tactical_targeting`, and `SimulationRecorder`. Verdict: **CONDITIONALLY DETERMINISTIC** on the full engine envelope when new stratagems activate (due to pre-existing `uuid.uuid4()` plan IDs inside `StratagemEngine` in `stochastic_warfare/c2/ai/stratagems.py`, outside Phase 133 ownership), and **DETERMINISTIC** across the entire FOW/deception/detection/RNG/recorder surface.
- **`$cross-doc-audit`**: Reconciled `docs/specs/fog-of-war-contact-continuation.md` and `docs/devlog/phase-133.md` against source, tests, `validate_docs_links.py`, and `mkdocs build --strict` (shared registry landing updates for `docs/remediation-backlog.md`, `docs/development-phases-block17.md`, and `docs/devlog/index.md` deferred to coordinator per strict file ownership).

---

## 6. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/detection/signatures.py` (frozen `SignatureProfile` & 5 sub-models, `to_state`/`from_state`/`validate_signature_profile`); `stochastic_warfare/detection/deception.py` (`Decoy`, `DeceptionRestorePlan`, `DeceptionEngine`, `format_decoy_id`, `validate_decoy_id`); `stochastic_warfare/detection/fog_of_war.py` (`FogOfWarRestorePlan` deception payload). |
| `L` (Loaded) | **Yes** | `SimulationRuntimeFactory` / `ScenarioLoader` builds `FogOfWarManager` with shared `DETECTION`-stream `DeceptionEngine` and loads `CalibrationSchema` (`enable_fog_of_war`, `enable_c2_friction`, `deception_phantom_count`) plus catalog `SignatureLoader` profiles (`test_canonical_state_roundtrip_all_catalog_profiles`, `test_fog_of_war_deception_continuation.py`). |
| `W` (Wired) | **Yes** | `battle_ooda_executor.py` (stratagem decoy deployment with registered echelon and logical `deploy_time`, plus `OBSERVE` `get_active_decoys()` assessment inflation) -> `battle.py:6630` (`update_decoys(dt)`) -> `fog_of_war.py` (`capture_checkpoint_snapshot`/`stage_state`/`commit_state`) -> `context_checkpoint.py` (`_validate_fow_targeting_bindings`). |
| `E` (Enabled/Disabled) | **Yes** | `test_production_deception_lifecycle_assessment_and_enabled_disabled_controls` (4 paired disabled controls: `enable_fog_of_war=False`, `enable_c2_friction=False`, `deception_phantom_count=0`, `EchelonLevel.COMPANY == 5`) and `test_disabled_fow_and_versionless_checkpoints_reject_retained_deception_atomically`. |
| `X` (Exercised) | **Yes** | `tests/integration/checkpoint/test_fog_of_war_deception_continuation.py` (29 production-path tests through `SimulationRuntimeFactory` -> `SimulationEngine` with real catalog units, sensors, comms, planning, stratagems, and recorder; zero mocks). |
| `O` (Observable Outcome) | **Yes** | Active production decoys deploy at real logical `deploy_time`, degrade to inactive (`effectiveness == 0.0, active == False`), record `StratagemActivatedEvent` / `SituationAssessedEvent`, and observably lower `SituationAssessment.force_ratio` vs `deception_phantom_count=0` / disabled controls. |
| `P` (Persisted / Exposed) | **Yes** | `test_production_v119_checkpoint_fresh_and_inplace_deception_continuation_exact` (exact fresh & in-place v119 restore across active, degraded, inactive, removed/counter-only decoys, custom 5-domain `SignatureProfile`, next-ID allocation), 24-case atomic rollback/retry matrix, detached `DeceptionEngine._rng` and `REM-036` COP fail-closed checks, and `test_same_seed_production_deception_replay_is_byte_exact`. |

---

## 7. Exact Verification Commands, Results, and Exclusions

All commands executed in the prepared `.venv` with `uv run --no-sync`:

1. `uv run --no-sync pytest tests/unit/detection/ tests/integration/detection/ tests/integration/checkpoint/test_fog_of_war_contacts.py tests/integration/checkpoint/test_fog_of_war_deception_continuation.py tests/integration/checkpoint/test_targeting_continuation.py tests/integration/checkpoint/test_performance_receipts.py tests/integration/checkpoint/test_era_contract.py tests/integration/movement/test_runtime_diagnostics.py tests/contracts/serialization/ tests/unit/core/test_rng_policy.py -q --tb=short -o addopts=`
   -> **1220 passed in 576.37s (0:09:36)** (0 failed, 0 skipped).
2. `uv run --no-sync pytest tests/unit/c2/ tests/integration/runtime/test_deferred_ooda.py -q --tb=short`
   -> **1431 passed, 1 warning in 39.29s** (0 failed, 0 skipped; warning is pre-existing `datetime.utcnow()` in `stochastic_warfare/c2/planning/process.py:505`).
3. `uv run --no-sync ruff check stochastic_warfare/detection/deception.py stochastic_warfare/detection/signatures.py stochastic_warfare/detection/fog_of_war.py stochastic_warfare/simulation/battle_ooda_executor.py stochastic_warfare/simulation/context_checkpoint.py tests/unit/detection/test_deception.py tests/unit/detection/test_signatures.py tests/unit/detection/test_contact_state.py tests/integration/checkpoint/test_fog_of_war_contacts.py tests/integration/checkpoint/test_fog_of_war_deception_continuation.py`
   -> **All checks passed!** (exit 0).
4. `uv run --no-sync python scripts/validate_test_evidence.py`
   -> **exit 0** (`587` annotated definitions, `511` annotation scopes, `157` `behavioral_oracle`, `376` `structural_only`).
5. `uv run --no-sync python scripts/validate_scenario_data.py`
   -> **PASSED** (`51` sensors, `184` units, `442/442` registry keys, `11` constellations, `3` ASAT weapons, `52` scenarios, `8388/8388` initial units, `1128/1128` overrides, `0` historical-claim deficits, `0` errors, `0` warnings).
6. `uv run --no-sync python scripts/validate_docs_links.py`
   -> **exit 0** (`{"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0}`).
7. `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase133-docs-site`
   -> **exit 0** (`Documentation built in 3.37 seconds`).
8. `git diff --check 4b290a5..HEAD`
   -> **exit 0**.
9. `scripts/evaluate_scenarios.py --seed 42 --no-details` across `suwalki_gap`, `taiwan_strait`, `calibration_urban_cbrn`, `calibration_air_ground`, `bekaa_valley_1982`
   -> **5/5 OK, 39/39 semantic fields exact match vs `4b290a5` baseline**.

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, longer catalog scenarios (`korean_peninsula`, `gulf_war_ew_1991`), and Monte Carlo studies were not run in this worker slice.

---

## 8. Residual Limitations

1. **Normal production FOW sensor scans do not consume active decoys as false contacts**: `BattleManager.prepare_tactical_interval()` (`stochastic_warfare/simulation/battle.py`, outside Phase 133 ownership) does not pass `fog_of_war.get_active_decoys()` into `update_with_receipt()`, and `SideWorldView.contacts`, `ObserverDetectionWitness`, `TacticalTargetingRuntime`, and `SIDE_FOW` exposure strictly bind hostile staged-roster units. Per `REM-046` Required proof, this scan-consumption boundary is explicitly retained as unsupported rather than papered over.
2. **Default loaded commander echelon in `scenario_loader.py`**: `stochastic_warfare/simulation/scenario_loader.py:113` (outside Phase 133 ownership) registers all scenario-loaded commanders in `OODALoopEngine` at `EchelonLevel.COMPANY (5)`, whereas `StratagemType.DECEPTION` requires `BATTALION (6+)`. `battle_ooda_executor.py` now honors each commander's real registered OODA `echelon_level`, so Battalion+ commanders trigger production deception stratagems while default Company commanders remain gated off (leaving all existing catalog scenarios unchanged).
3. **Pre-existing non-deterministic `uuid.uuid4()` in `StratagemEngine`**: `stochastic_warfare/c2/ai/stratagems.py` (outside Phase 133 ownership) mints `stratagem_id` via `uuid.uuid4()`, which causes `context.stratagem_engine` plan keys to differ across independent runs or post-restore activations even when `fog_of_war`, `deception`, `RNGManager`, `clock`, `units`, `battle`, `tactical_targeting`, and `SimulationRecorder` are 100% identical.
4. **Custom or populated COP/data-link state remains unsupported (`REM-036`)**: `FogOfWarManager.validate_checkpoint_boundary()` continues to fail closed on non-default `DataLinkConfig` or populated `_data_link_networks`/`_unit_networks`.

---

## Postmortem

### Verdict
- **Scope**: On target (all 6 requirements of Phase 133 / REM-046 delivered strictly within assigned file ownership; zero edits to `_CHECKPOINT_VERSION`, shared registries, or unowned modules).
- **Quality**: High (complete immutable signature persistence, double-fingerprinted owner-bound staging/commit, zero duplicate RNG ownership, 24-case atomic rollback matrix, zero lint/contract/evidence/docs issues).
- **Integration**: Fully proven across `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> DefaultBattleOODAExecutor -> FogOfWarManager -> DeceptionEngine -> SituationAssessor -> SimulationRecorder` with paired enabled/disabled controls and fresh/in-place v119 continuation, while honestly declaring the retained unsupported FOW scan-consumption boundary.
- **New deficits surfaced (outside Phase 133 ownership)**:
  - `StratagemEngine` (`stochastic_warfare/c2/ai/stratagems.py`) mints `stratagem_id` with `uuid.uuid4()` instead of a deterministic counter / `C2` RNG stream, breaking raw byte equality of `context.stratagem_engine` across independent same-seed runs when stratagems activate (tracked in Residual Limitations §8.3).
  - `ScenarioLoader` (`stochastic_warfare/simulation/scenario_loader.py:113`) registers all commanders at `EchelonLevel.COMPANY (5)` rather than per-unit/organization echelon, keeping `StratagemType.DECEPTION` (`min_echelon=6`) inactive on shipped scenarios until commander echelon authoring is wired (tracked in Residual Limitations §8.2).
- **Action items for coordinator landing**:
  - Update `docs/remediation-backlog.md` summary row and `## REM-046` section to **Closed** in Phase 133 (`D=Yes, L=Yes, W=Yes, E=Yes, X=Yes, O=Yes, P=Yes`) linking `[Phase 133 postmortem](devlog/phase-133.md#postmortem)`.
  - Update `docs/development-phases-block17.md` status from **Not started** to **Complete** (`REM-046` closed).
  - Add Phase 133 entry to `docs/devlog/index.md` linking `phase-133.md`.

### What Went Well
- Tracing the versionless legacy checkpoint helpers (`tests/conftest.py`, `test_targeting_continuation.py`, `test_performance_receipts.py`) early revealed that existing untouched tests pop `cadence`/`scan_counts`/`observer_track_supports` but not `"deception"`; designing `allow_legacy_state=True` to accept pristine empty `"deception"` while strictly rejecting any retained legacy decoys or nonzero counter kept 100% of untouched checkpoint suites green with zero out-of-scope edits.
- Checking `tests/unit/simulation/test_subsystem_lifecycle.py` before hardening `SignatureProfile` avoided breaking an untouched test's constructor kwargs while keeping `SignatureProfile` frozen and enforcing strict exact-key/domain validation at the `to_state`/`from_state`/`validate_signature_profile` boundary.
- Running `tests/contracts/serialization/test_battle_executor_boundaries.py` immediately caught private `_commanders` / `hasattr` access in `battle_ooda_executor.py` and drove clean use of `OODALoopEngine.get_state()`.

### Surprises and Course Corrections
- **Hardcoded `echelon=5` in `battle_ooda_executor.py`**: Probing shipped FOW+C2 scenarios revealed that `evaluate_deception_opportunity` was previously unreachable in production because `battle_ooda_executor.py` hardcoded `echelon=5` against `StratagemType.DECEPTION`'s Battalion (`6+`) requirement. Reading the commander's registered `echelon_level` unlocked real zero-mock production stratagem deployment without perturbing any shipped scenario.
- **Pre-existing `uuid.uuid4()` in `StratagemEngine`**: Running a real zero-mock same-seed production replay with active stratagems surfaced non-deterministic `stratagem_id` UUIDs in `context.stratagem_engine` while confirming 100% byte-exact equality across `fog_of_war`, `deception`, `RNGManager`, `clock`, `units`, `battle`, `tactical_targeting`, and `SimulationRecorder`.
- **Disabled-FOW chronology ordering**: Injecting a `deploy_time=1060s` decoy into a `10s`-elapsed disabled-FOW checkpoint triggered chronology validation (`deploy_time <= checkpoint_elapsed_s`) before the disabled-FOW check, proving both guards enforce fail-closed ordering cleanly.

### Guardrails for Future Phases
- Never serialize `"rng_state"` inside `DeceptionEngine`; `RNGManager` is the sole `DETECTION` stream owner and `FogOfWarManager.validate_runtime_bindings()` must always verify shared generator identity.
- Do not add `extra="forbid"` directly to `SignatureProfile`'s class config without first cleaning up `tests/unit/simulation/test_subsystem_lifecycle.py:177`; enforce strict schema topology via `signature_profile_from_state()` / `validate_signature_profile()`.
- Keep `REM-036` (`DataLinkConfig` / `_data_link_networks` / `_unit_networks`) fail-closed in `FogOfWarManager.validate_checkpoint_boundary()` until Phase 123 implements full COP/data-link persistence.
