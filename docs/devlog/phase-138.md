# Phase 138: Battle-Scoped Detection Scan-History Lifecycle Integrity (REM-051)

- **Status**: Complete (implemented and verified on share worktree starting from `6e812c6`; shared registry updates listed for coordinator landing)
- **Remediation closed**: REM-051 (`docs/remediation-backlog.md`, Block 20)
- **Specification**: [Fog-of-War Contact Continuation — Battle-Scoped Scan-History Lifecycle](../specs/fog-of-war-contact-continuation.md#battle-scoped-detection-scan-history-lifecycle-phase-138-rem-051)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`, strictly compatible inside `fog_of_war` `TYPED_ATOMIC` payload)

---

## 1. Objective and Contract

Prior to Phase 138 (`REM-051`), `SimulationEngine._step_interval()` resolved a completed battle and then reached through private `getattr(getattr(ctx, "fog_of_war", None), "_detection", None)` to call `det_eng.reset_scan_counts()`. Although Phase 122 (`REM-035`) added a temporary `if not self._battle.active_battles:` guard specifically to prevent wiping a surviving concurrent battle while preserving `REM-051` scope for Phase 138, four lifecycle defects remained:

1. **No single typed public scan-history owner**: Dwell/integration-gain scan counters lived in a raw `DetectionEngine._scan_counts` dict with no typed lifecycle owner for creation, update, explicit expiration, or battle-scoped pruning by complete 5-tuple semantic identity `(side, observer_unit_id, source_equipment_index, sensor_id, target_id)`.
2. **Stale Battle A history survived while Battle B was active**: When Battle A resolved while Battle B remained active, `if not self._battle.active_battles:` skipped cleanup completely, leaving Battle A's retired scan counts in live state and checkpoints (and allowing stale integration gain to carry across resolved battles if surviving units later re-engaged).
3. **Global wipe on final battle resolution**: Once the last active battle resolved, `det_eng.reset_scan_counts()` cleared the entire dictionary globally, erasing even unrelated active non-participant observer scan counts.
4. **Silent `getattr`/`hasattr` skip on missing or detached owners**: Reaching through `getattr(getattr(ctx, "fog_of_war", None), "_detection", None)` and `hasattr(det_eng, "reset_scan_counts")` silently skipped cleanup instead of failing closed when FOW was enabled with a missing, wrong-type, or detached owner.

Phase 138 closes `REM-051` with the following contract:

- **One typed public scan-history owner (`DetectionScanHistory`)**: Defined in `stochastic_warfare/detection/detection.py` alongside `DetectionScanKey` (strict 5-tuple `(side, observer_unit_id, source_equipment_index, sensor_id, target_id)`), `BattleScanPruneScope` (validating non-empty `participant_unit_ids`, `retired_unit_ids <= participant_unit_ids`, and strict disjointness from surviving active battles' `protected_unit_ids`), and `ScanHistoryPruneReceipt`. `DetectionEngine` owns one `DetectionScanHistory` instance exposed via `engine.scan_history` (with compatibility properties forwarding `_scan_counts`, `_scan_count_lock`, and `_scan_count_snapshot_owner` to the single underlying store so zero split-brain copies exist).
- **Typed public FOW battle-resolution transaction**: `FogOfWarManager` (`stochastic_warfare/detection/fog_of_war.py`) exposes `snapshot_scan_history()`, `get_scan_count()`, `prepare_battle_scan_prune()`, `validate_prepared_battle_scan_prune()`, `commit_prepared_battle_scan_prune()`, `abort_battle_scan_prune()`, `prune_battle_scan_history()`, and `expire_scan_history_identities()`. `FogOfWarScanPrunePlan` is owner-bound, SHA-256 sealed across scope, baseline, surviving, and pruned snapshots, and mutually exclusive with active FOW update transactions, witness clears, and checkpoint capture.
- **Battle-scoped retirement policy**: An observer-owned 5-tuple identity is retired by `BattleScanPruneScope` iff (a) both `observer_unit_id` and `target_id` participated in the resolved battle (so disengaged surviving units restart fresh at scan `1` upon target reappearance), or (b) either endpoint belongs to `retired_unit_ids` (non-`ACTIVE` / departed battle members). Surviving concurrent battles, unrelated active non-participant observers, active-survivor cross-observations, and standalone legacy two-tuple counters are preserved untouched. Duplicate resolution is an exact idempotent no-op with zero RNG consumption.
- **Fail-closed `SimulationEngine` wiring and rollback**: `stochastic_warfare/simulation/engine.py` removes all private `_detection` reach-through and `reset_scan_counts()` calls. Tactical battle resolution stages `_prepare_resolved_battle_scan_prune(ctx, battle)` **before** calling `resolve_battle(...)` (restoring `battle.active` if pre-resolution validation fails), aborts the staged plan if `resolve_battle(...)` raises, and commits atomically via `commit_prepared_battle_scan_prune(plan)` after `resolve_battle(...)` succeeds. Minor-battle `auto_resolve` in `_handle_new_battles(...)` validates FOW/detection bindings before `auto_resolve` and executes battle-scoped `prune_battle_scan_history(...)` immediately after. Missing, wrong-type, or detached `FogOfWarManager` / `DetectionEngine` / `DetectionScanHistory` / `DETECTION`-RNG owners fail closed before mutation.
- **Strict v119 checkpoint cross-validation**: Preserves `_CHECKPOINT_VERSION == 119` and the 8-key `fog_of_war` payload. `FogOfWarManager.stage_state()` cross-validates every observer-owned 5-tuple `scan_counts` entry against `expected_sides`, `expected_target_sides` (observer on reporting side; hostile staged-roster target or retained staged decoy), `expected_sensor_bindings` (exact `(side, source_equipment_index, sensor_id)` on that observer), and `DetectionEngine.scan_counts`. `context_checkpoint.py:_validate_fow_targeting_bindings()` rejects retained observer-owned 5-tuple `scan_counts` when `enable_fog_of_war=False`.

---

## 2. Production Red-to-Green Evidence

### Before Phase 138 (`6e812c6` baseline)
Running a factory-built 2-battle FOW scenario (`SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`, `battle_0000` `[blue_m1a1_0000, red_t72m_0000]` + `battle_0001` `[blue_m1a1_0001, red_t72m_0001]`, `enable_fog_of_war=True`, seed `138`) on clean `6e812c6`:
- After 2 tactical ticks: `2` scan-count entries accumulated (1 per battle).
- After eliminating `red_t72m_0000` and resolving `battle_0000` on tick 3 while `battle_0001` remained active:
  - `stale Battle A entries remaining = 1`: `observer-v1:["blue","blue_m1a1_0000",3,"vvs2_commander_viewer","red_t72m_0000"] = 2` remained unpruned.
  - `hasattr(ctx.detection_engine, "scan_history") == False` and `hasattr(ctx.fog_of_war, "prune_battle_scan_history") == False`.
  - `engine.py:1338-1348` reached through `getattr(getattr(ctx, "fog_of_war", None), "_detection", None)` to call global `reset_scan_counts()`.

### After Phase 138
On the exact same 2-battle FOW probe:
- Resolving `battle_0000` immediately pruned `battle_0000`'s retired identity (`stale Battle A entries = 0`), while `battle_0001` survived and incremented cleanly (`[('blue_m1a1_0001', 'red_t72m_0001', 3)]`).
- In the symmetric two-sided `m1a2` vs `m1a2` (`visibility_m=700.0`, `dist=950.0`) concurrent-battle oracle (`test_resolving_battle_a_prunes_only_battle_a_and_preserves_battle_b_identically_to_unresolved_control`), Battle B's scan counts, `ObserverDetectionWitness` (`snr_db`, `probability`, `detected`, geometry), `SideWorldView.contacts`, `IndexedFOWRNG` decisions, and Battle B recorded events matched the unresolved control **bit-for-bit identically**, while the wiped negative control (simulating legacy `reset_scan_counts()`) suffered an observable detection loss / `>2.0 dB` SNR drop and `>0.10` `Pd` drop on Battle B.

---

## 3. Implementation Summary

### Files Modified / Added (9 files, strictly within Phase 138 ownership)

- **Production detection & simulation (4)**:
  - `stochastic_warfare/detection/detection.py`: added `DetectionScanKey`, `BattleScanPruneScope`, `ScanHistoryPruneReceipt`, and `DetectionScanHistory` (creation, update, explicit `expire_keys`/`expire_units`, staged/atomic `stage_battle_prune`/`prune_battle`, canonical snapshots, and state staging via shared `_prune_observer_entries`); wired `DetectionEngine` to own `self._scan_history` (`engine.scan_history`) while preserving exact compatibility properties and Phase 142's single-snapshot `_stage_fow_scan_count_values` fast path.
  - `stochastic_warfare/detection/fog_of_war.py`: added `FogOfWarScanPrunePlan`, `_active_scan_prune` mutual exclusion across update/witness-clear/checkpoint boundaries, strengthened `validate_internal_bindings()` to require exact `DetectionEngine` and `DetectionScanHistory` owners, added public `snapshot_scan_history()`, `get_scan_count()`, `prepare_battle_scan_prune()`, `validate_prepared_battle_scan_prune()`, `commit_prepared_battle_scan_prune()`, `abort_battle_scan_prune()`, `prune_battle_scan_history()`, and `expire_scan_history_identities()`, and added strict v119 `stage_state()` cross-validation of observer-owned 5-tuple `scan_counts` against `expected_sides`, `expected_target_sides`, `deception_plan._decoys`, and `expected_sensor_bindings`.
  - `stochastic_warfare/simulation/context_checkpoint.py`: extended `_validate_fow_targeting_bindings()` to reject observer-owned 5-tuple `scan_counts` when `enable_fog_of_war=False`.
  - `stochastic_warfare/simulation/engine.py`: removed `getattr(..., "_detection", None)` reach-through and global `reset_scan_counts()`; added `_validate_battle_resolution_fow_owner()`, `_build_resolved_battle_scan_prune_scope()`, `_prepare_resolved_battle_scan_prune()`, `_commit_resolved_battle_scan_prune()`, and `_abort_resolved_battle_scan_prune()`; wired transactional prepare/resolve/commit with `battle.active` rollback in `_step_interval()` and battle-scoped owner validation + pruning in `_handle_new_battles()` for `auto_resolve`.
- **Tests (3)**:
  - `tests/unit/detection/test_scan_history_lifecycle.py` (22 unit tests covering `DetectionScanKey`/`BattleScanPruneScope` validation, `DetectionScanHistory` create/update/expire/prune/rollback, `FogOfWarManager` staged prepare/validate/commit/abort/idempotence/mutual-exclusion/tamper/detached-owner fail-closed behavior, and `stage_state()` 5-tuple roster/attachment cross-validation).
  - `tests/integration/detection/test_battle_scan_history_lifecycle.py` (9 production `SimulationRuntimeFactory` / `SimulationEngine` behavioral tests covering multi-battle unresolved control equivalence + wiped negative control, final-battle resolution preserving unrelated active non-participant scans, duplicate-resolution idempotence / empty-state / no-FOW paths, battle merge & split transitions, reinforcement & disengaged target reappearance policy, invalid/detached-owner fail-closed rollback including `battle.active` restoration mid-step, auto-resolve scoped pruning, and structural no-reach-through guardrail).
  - `tests/integration/checkpoint/test_fog_of_war_scan_history_continuation.py` (5 v119 checkpoint/restore behavioral tests covering exact post-resolution fresh & in-place byte continuation, pre-resolution + disengagement/reappearance continuation, 7-case atomic corruption/rollback/retry matrix, disabled-FOW observer scan-count rejection + active-prune checkpoint blocking, and same-seed deterministic replay).
- **Documentation (2)**:
  - `docs/specs/fog-of-war-contact-continuation.md`: added `### Battle-scoped detection scan-history lifecycle (Phase 138 / REM-051)` and closure reference.
  - `docs/devlog/phase-138.md`: this devlog and postmortem.

---

## 4. Scenario Evaluation Comparison (`$evaluate-scenarios`)

Five representative shipped FOW-enabled scenarios were evaluated via `scripts/evaluate_scenarios.py --seed 42 --no-details` on clean baseline `6e812c6` (`/tmp/phase138-baseline/*.json`) and on the finalized post-`$simplify` Phase 138 tree (`/tmp/phase138-after/*.json`):

| Scenario | Ticks | Casualties | Engagements | Moved | Issues | Semantic Fields Checked | Delta vs `6e812c6` |
|---|---:|---:|---:|---:|---:|---:|---|
| `suwalki_gap` | 51 | 16 | 65 | 13/39 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `taiwan_strait` | 111 | 10 | 33 | 14/32 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `bekaa_valley_1982` | 46 | 9 | 52 | 46/65 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `calibration_air_ground` | 120 | 10 | 14 | 14/16 | 0 | 39 | **Exact match** (`UNCHANGED`) |
| `calibration_urban_cbrn` | 82 | 3 | 32 | 14/14 | 0 | 39 | **Exact match** (`UNCHANGED`) |

All 5/5 scenarios matched on 39/39 non-timing semantic fields with zero regressions and zero issues. Evaluator exclusions (`test_campaign*`, `benchmark_*`) and unrun slower catalog scenarios (`korean_peninsula`, `gulf_war_ew_1991`) are noted explicitly below.

---

## 5. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Consolidated three duplicated locked validate/partition/swap loops in `DetectionScanHistory` (`expire_keys`, `expire_units`, `prune_battle`) into one `_prune_observer_entries(...)` helper; extracted `_require_idle_scan_history_transaction(...)` in `FogOfWarManager` and removed a redundant `getattr` after exact `DetectionEngine` type verification in `validate_internal_bindings()`; removed `validate_checkpoint_boundary()` from `engine.py` battle-resolution hooks so battle-scoped scan pruning remains decoupled from `REM-036` `DataLinkConfig` checkpoint guards. All suites and scenario evaluations were re-run cleanly after these fixes. Verdict: **READY AFTER IN-SCOPE FIXES**.
- **`$validate-conventions`**: Static scan across all four touched production modules confirmed zero Python `random`, zero module-level `np.random` draws or hidden generator construction, zero wall-clock calls, zero `print()`, zero `uuid4`, strict public type hints, one-way `detection -> simulation` dependencies, `tests/contracts/serialization/` passing (12/12), and `ruff check` passing with zero findings across all 7 touched Python files. Verdict: **CLEAN**.
- **`$audit-determinism`**: All scan-history sorting, pruning receipts, fingerprints, and canonical checkpoint encodings use deterministic bytewise / sorted keys; battle-scoped pruning consumes zero RNG (verified against `RNGManager.get_state()` before/after prune and duplicate prune); Battle B's `IndexedFOWRNG` transcript and outcomes match the unresolved control identically; cross-process `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` multi-battle resolution runs produced **byte-identical 87,460-byte v119 checkpoints** (`SHA-256 6c3419199d64a9972524def46e380f63dc7f2cc10c00d0e0e4da5f02d0d6e94f`). Verdict: **DETERMINISTIC**.
- **`$cross-doc-audit`**: Reconciled `docs/specs/fog-of-war-contact-continuation.md` and `docs/devlog/phase-138.md` against source, tests, `scripts/validate_docs_links.py`, and `mkdocs build --strict` (shared registry landing updates for `docs/remediation-backlog.md`, `docs/development-phases-block20.md`, and `docs/devlog/index.md` deferred to coordinator per strict file ownership).

---

## 6. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/detection/detection.py` (`DetectionScanKey`, `BattleScanPruneScope`, `ScanHistoryPruneReceipt`, `DetectionScanHistory`); `stochastic_warfare/detection/fog_of_war.py` (`FogOfWarScanPrunePlan`, `prepare_battle_scan_prune`, `validate_prepared_battle_scan_prune`, `commit_prepared_battle_scan_prune`, `abort_battle_scan_prune`, `prune_battle_scan_history`, `expire_scan_history_identities`, `snapshot_scan_history`, `get_scan_count`); `tests/unit/detection/test_scan_history_lifecycle.py` (22 tests). |
| `L` (Loaded) | **Yes** | `SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> ScenarioLoader` constructs the exact shared `DetectionEngine` (`engine.scan_history`) and `FogOfWarManager` bound to `RNGManager.get_stream(ModuleId.DETECTION)` and catalog `SensorAttachment` loadouts (`tests/integration/detection/test_battle_scan_history_lifecycle.py`). |
| `W` (Wired) | **Yes** | `stochastic_warfare/simulation/engine.py` (`_step_interval()` tactical resolution prepare/resolve/commit with `battle.active` rollback; `_handle_new_battles()` `auto_resolve` owner check + scoped prune; zero private `_detection` reach-through or global `reset_scan_counts()`); `fog_of_war.py` (`stage_state()` 5-tuple cross-validation); `context_checkpoint.py` (`_validate_fow_targeting_bindings()` disabled-FOW observer scan-count guard). |
| `E` (Enabled/Disabled) | **N/A** | Written reason: battle-scoped scan-history ownership and pruning is a mandatory lifecycle integrity invariant whenever fog-of-war runs, not an optional toggleable feature (per `docs/remediation-backlog.md` `REM-051` and Block 20 Phase 138). Both the no-FOW (`enable_fog_of_war=False`, with and without `FogOfWarManager`) and disabled-FOW checkpoint rejection controls are still explicitly verified. |
| `X` (Exercised) | **Yes** | `tests/integration/detection/test_battle_scan_history_lifecycle.py` (9 production-path tests through `SimulationRuntimeFactory` / `SimulationEngine` covering concurrent same-side battles, final-battle non-participant preservation, duplicate/empty/no-FOW paths, merge/split, reinforcement & disengaged target reappearance, invalid/detached-owner rollback, and auto-resolve). |
| `O` (Observable Outcome) | **Yes** | `test_resolving_battle_a_prunes_only_battle_a_and_preserves_battle_b_identically_to_unresolved_control` proves Battle B's scan counts, `ObserverDetectionWitness` (`snr_db`, `probability`, detections), `SideWorldView.contacts`, `IndexedFOWRNG` decisions, and recorded events match the unresolved control identically while the legacy-wipe negative control loses detections / drops `snr_db` by `>2.0 dB` and `probability` by `>0.10`; `test_reinforcement_and_target_reappearance_scan_history_policy` proves reappearing units restart cleanly at scan count `1`. |
| `P` (Persisted / Exposed) | **Yes** | `tests/integration/checkpoint/test_fog_of_war_scan_history_continuation.py` (5 v119 suites proving exact post-resolution and pre-resolution fresh & in-place byte continuation, 7-case atomic corruption/rollback/retry matrix, disabled-FOW observer scan-count rejection, active-prune checkpoint blocking, and same-seed byte-identical replay), plus cross-process `PYTHONHASHSEED` byte-identity check. |

---

## 7. Exact Verification Commands, Results, and Exclusions

All commands executed in the prepared `.venv` with `uv run --no-sync` on the finalized post-`$simplify` code:

1. `uv run --no-sync pytest tests/unit/detection/ tests/integration/detection/ tests/integration/checkpoint/test_fog_of_war_scan_history_continuation.py tests/integration/checkpoint/test_fog_of_war_deception_continuation.py tests/integration/checkpoint/test_battle_topology_continuation.py tests/integration/checkpoint/test_targeting_continuation.py tests/integration/checkpoint/test_performance_receipts.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/checkpoint/test_era_contract.py tests/integration/runtime/test_multi_battle_topology.py tests/unit/checkpoint/ tests/unit/simulation/test_simulation_engine.py tests/unit/simulation/test_auto_resolve.py tests/unit/core/test_rng_policy.py tests/contracts/serialization/ -q --tb=short -o addopts=`
   -> **1453 passed in 593.95s (0:09:53)** (0 failed, 0 skipped, 0 warnings).
2. `uv run --no-sync pytest tests/integration/checkpoint/test_fog_of_war_contacts.py -k "not test_contacts_continue_through_coast_loss_redetection_and_events" -q --tb=short -o addopts=`
   -> **26 passed, 1 deselected in 101.62s (0:01:41)** (0 failed, 0 skipped; see Residual Limitation #1 regarding the 1 pre-existing `469f269` / `REM-035` deselected test).
3. `uv run --no-sync ruff check stochastic_warfare/detection/detection.py stochastic_warfare/detection/fog_of_war.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/context_checkpoint.py tests/unit/detection/test_scan_history_lifecycle.py tests/integration/detection/test_battle_scan_history_lifecycle.py tests/integration/checkpoint/test_fog_of_war_scan_history_continuation.py`
   -> **All checks passed!** (exit 0).
4. `uv run --no-sync python scripts/validate_test_evidence.py`
   -> **exit 0** (`588` annotated definitions, `512` annotation scopes, `157` `behavioral_oracle`, `377` `structural_only`).
5. `uv run --no-sync python scripts/validate_docs_links.py`
   -> **exit 0**.
6. `uv run --no-sync mkdocs build --strict --site-dir /tmp/phase138-docs-site`
   -> **exit 0**.
7. `git diff --check 6e812c6..HEAD`
   -> **exit 0**.
8. `scripts/evaluate_scenarios.py --seed 42 --no-details` across `suwalki_gap`, `taiwan_strait`, `bekaa_valley_1982`, `calibration_air_ground`, `calibration_urban_cbrn`
   -> **5/5 OK, 39/39 non-timing semantic fields exact match vs `6e812c6` baseline**.
9. Cross-process `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` multi-battle FOW resolution + continuation probe
   -> **byte-identical 87,460-byte v119 checkpoints** (`SHA-256 6c3419199d64a9972524def46e380f63dc7f2cc10c00d0e0e4da5f02d0d6e94f`).

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, longer catalog scenarios (`korean_peninsula`, `gulf_war_ew_1991`), and Monte Carlo studies were not run in this worker slice.

---

## 8. Residual Limitations

1. **Pre-existing `REM-035` fixture interaction in `tests/integration/checkpoint/test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events`**: That test constructs `_three_side_parallel_scenario()` (3 closely spaced battleships) and expects all three sides to stay active through tick 125. Prior commit `469f269` (`REM-035`) collapsed those 3 overlapping pairwise battles into one 3-side `battle_0000`, reducing morale-check cadence from 3x/tick to 1x/tick and causing `blue` and `red` to rout at tick 96 (`step +94`) **before** any battle resolves (and therefore before Phase 138's battle-resolution scan-history hook ever executes). The test was left untouched to avoid mixing unrelated `REM-035` fixture changes into Phase 138 and is reported explicitly for follow-up.
2. **Standalone `DetectionEngine.reset_scan_counts()` retained for direct unit-test compatibility**: `DetectionEngine.reset_scan_counts()` remains solely for direct non-FOW standalone callers (`tests/unit/detection/test_fidelity.py::test_reset_scan_counts`) and delegates to `self._scan_history.clear_all()`; zero production simulation callers invoke it.
3. **Within-battle missed-scan / LOS-break dwell decay**: Within an active battle (prior to resolution), pre-RNG misses (range/LOS/FOV) continue not to decay accumulated integration gain, preserving exact single-battle shipped scenario physics (`5/5 UNCHANGED`). Explicit identity/unit expiration is exposed via `DetectionScanHistory.expire_keys()` / `expire_units()` and `FogOfWarManager.expire_scan_history_identities()`.

---

## Postmortem

### Verdict
- **Scope**: On target (all 5 requirements of Phase 138 / REM-051 delivered strictly within assigned file ownership; `_CHECKPOINT_VERSION == 119` untouched; zero edits to shared registries or unowned modules).
- **Quality**: High (single typed `DetectionScanHistory` owner, SHA-256-sealed owner-bound `FogOfWarScanPrunePlan` transaction with mutual exclusion, zero `_detection` reach-through or `reset_scan_counts()` calls in `engine.py`, full `battle.active` and atomic checkpoint rollback, zero lint/contract/evidence/docs issues).
- **Integration**: Fully proven across `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> BattleManager -> FogOfWarManager -> DetectionEngine -> DetectionScanHistory -> SimulationRecorder` with unresolved-control equivalence, wiped-negative-control outcome contrast, merge/split/reinforcement/reappearance lifecycle coverage, and fresh/in-place v119 byte continuation.
- **New deficits surfaced (outside Phase 138 ownership)**:
  - Pre-existing `469f269` (`REM-035`) fixture mismatch in `tests/integration/checkpoint/test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events` where collapsing 3 overlapping battles into one 3-side battle changes morale-check frequency on seed `91115` and terminates at tick 96 (documented in Residual Limitation #1).
- **Action items for coordinator landing**:
  1. Update `docs/remediation-backlog.md` summary row and `## REM-051` section to **Closed** in Phase 138 (`D=Yes, L=Yes, W=Yes, E=N/A, X=Yes, O=Yes, P=Yes`) linking `[Phase 138 postmortem](devlog/phase-138.md#postmortem)`.
  2. Update `docs/development-phases-block20.md` status from **Not started** to **Complete** (`REM-051` closed, retiring Block 20 with Phase 138 complete and Phases 139–140 already retired).
  3. Add Phase 138 entry to `docs/devlog/index.md` (and `mkdocs.yml` if phase devlogs are enumerated there) linking `phase-138.md`.

### What Went Well
- Auditing `tests/unit/detection/test_fow_receipts.py` before introducing `DetectionScanHistory` preserved Phase 142's exact single-snapshot `_stage_fow_scan_count_values` fast path and monkeypatch contracts, keeping all 1,030 existing detection/FOW tests green on the first run.
- Staging `FogOfWarScanPrunePlan` before `BattleManager.resolve_battle()` and restoring `battle.active` on preparation failure closed the rollback gap when `check_battle_termination()` marks `battle.active = False` before resolution runs.
- Self-review under `$simplify` caught the spurious `validate_checkpoint_boundary()` call inside `engine.py` battle-resolution hooks that would have coupled battle resolution to `REM-036` `DataLinkConfig` checkpoint restrictions, keeping REM-051 cleanly decoupled.
