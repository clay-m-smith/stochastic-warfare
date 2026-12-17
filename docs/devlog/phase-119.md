# Phase 119: Guerrilla Concealment State Integrity (REM-032)

- **Status**: Complete (implemented and verified on isolated `share` worktree branched from `main` `f86941f`; shared registry landing updates listed for coordinator)
- **Remediation closed**: REM-032 (`docs/remediation-backlog.md`, Block 13)
- **Specification**: [guerrilla-concealment-lifecycle.md](../specs/guerrilla-concealment-lifecycle.md)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`; both `unconventional_engine` and `population_manager` upgraded to `TYPED_ATOMIC`)

---

## 1. Objective and Contract

Prior to Phase 119, guerrilla populated-area disengagement had three layered defects:

1. **Retired morale-rout proxy / runtime crash**: Phase 68's original blend mechanic wrote `UnitStatus.ROUTING` as a stand-in for blending into a civilian population (corrupting `MoraleRuntime` ownership). Phase 113 replaced that proxy with a fail-closed `UnsupportedGuerrillaBlendError` guard in `DefaultBattleEngagementExecutor`, leaving populated-area guerrilla concealment non-functional.
2. **Broken production population density boundary**: `ScenarioLoader._create_optional_engines()` wired `ctx.population_manager = CivilianManager(bus, pop_rng)` — an object that does **not** implement `density_at()` — while `battle_engagement_executor.py` queried nonexistent `ctx.population_engine.get_density_at(...)` (in both guerrilla disengage and human-shield ROE checks), silently returning `0.0` everywhere.
3. **Missing non-morale concealment lifecycle, FOW/targeting integration, victory accounting, and v119 atomic checkpointing**: No typed concealment state owner existed to handle detection severance, targetability exclusion, movement suppression, logical-time reconstitution/COIN screening/dispersal, explicit overt vs concealed vs dispersed roster accounting, recorder/API exposure, or `TYPED_ATOMIC` v119 continuation.

Phase 119 closes `REM-032` with the following production contract (detailed in [guerrilla-concealment-lifecycle.md](../specs/guerrilla-concealment-lifecycle.md)):

- **Authoritative population-density boundary (`terrain/population.py`, `simulation/scenario_config.py`, `simulation/scenario_loader.py`)**:
  - Strict frozen Pydantic v2 models `PopulationZoneConfig` (circular `center`+`radius_m` or polygonal `boundary`, `density_per_km2 >= 0`, `disposition`, optional `sympathetic_side`) and `PopulationScenarioConfig` (`extra="forbid"`, `allow_inf_nan=False`, accepting both Python tuples and strict-JSON lists for `zones`).
  - `PopulationManager.from_scenario_config(...)` builds a deterministic raster + polygonal region boundary with sub-cell anti-aliasing, returns `0.0` strictly outside grid bounds (zero edge-clamping fabrication), exposes `contains()`, `density_at()`, `is_populated_at()`, `disposition_at()`, `region_at()`, `query_at()`, `raster_fingerprint()`, and implements `TYPED_ATOMIC` `get_state()`/`stage_state()`/`commit_state()`/`set_state()`.
  - `ScenarioLoader._preflight_population_and_concealment(...)` validates population bounds, side references, and fail-closed coupling (`unconventional.concealment.enabled=True` requires both `enable_unconventional_warfare=True` and an explicit `population` config) **before** unit construction or RNG draws. Removed the bogus `CivilianManager` wiring on `ctx.population_manager`; scenarios without `population` receive `ctx.population_manager = None`.
- **Typed non-morale concealment state owner (`combat/concealment.py`, `combat/unconventional.py`)**:
  - `ConcealmentState`: `ACTIVE`, `CONCEALED`, `RE_EMERGED`, `DISCOVERED`, `DISPERSED`.
  - Strict Pydantic `GuerrillaConcealmentConfig` (`enabled: StrictBool = False` default, `config_fingerprint()`) under `CampaignScenarioConfig.unconventional.concealment`.
  - Five frozen JSON-native events (`source=ModuleId.COMBAT`): `GuerrillaConcealedEvent`, `GuerrillaBlendFailedEvent`, `GuerrillaReEmergedEvent`, `GuerrillaDiscoveredEvent`, `GuerrillaDispersedEvent` (with `EventRecorder` restoring `discovering_unit_ids` as `tuple[str, ...]`).
  - `GuerrillaConcealmentManager` (composed inside `UnconventionalWarfareEngine`) preserves `UnitStatus.ACTIVE` and never mutates `MoraleRuntime` or writes `UnitStatus.ROUTING`; uses `ModuleId.COMBAT` RNG for blend/reconstitution draws and `ModuleId.POPULATION` RNG for tick-size-invariant Koopman-Washburn/Quinlivan COIN screening discovery; rolls back record, `unit.speed`, and RNG bit-generator state atomically if `EventBus.publish(...)` raises.
  - Removes retired `UnsupportedGuerrillaBlendError`, replaces both broken `population_engine.get_density_at` call sites in `battle_engagement_executor.py`, guards against same-tick `pending_damage` destruction/disable split-brain, and records non-incapacitating direct-fire guerrilla casualties into `owner.record_cumulative_casualties(...)` when concealment is enabled so modern direct-fire COIN combat genuinely exercises disengage/blend.
- **Detection, targeting, battle, movement, logical-time progression, victory, & API exposure**:
  - `FogOfWarManager`: `update_with_receipt(..., concealed_target_ids=...)` excludes concealed/dispersed units from conventional acquisition and transitions existing contacts/tracks to `TrackStatus.LOST` (retaining `IntelFusionEngine` monotonic `fow_track_counters` invariants) while dropping witnesses and observer supports; `purge_concealed_contacts()` handles post-battle non-tactical ticks atomically alongside `TacticalTargetingRuntime.invalidate_prepared_interval()` so `SIDE_FOW` never leaks concealed units after battle disengagement.
  - `BattleManager`, `DefaultBattleMovementExecutor`, `CampaignManager`, `SimulationEngine`: exclude `CONCEALED`/`DISPERSED` units from engagement detection, active-enemy lists, LOD staging, overt movement (`MovementReason.INACTIVE`), targeting pictures (`NO_CONTACT` for concealed, `TARGET_INACTIVE` for dispersed, preserving Phase 130 `REM-043` closed 36-member `TargetingDisposition` partition), same-tick morale checks (filtering units passed into `_execute_morale` without modifying `_execute_morale` owned by `REM-033`), and resolution closing range; set `concealment_score = 0.0` during post-discovery exposure windows; terminate battles as `"disengaged"` rather than `"force_destroyed_<side>"` when concealed survivors remain; advance concealment lifecycle in logical time at Step `5d` (avoiding Step `5a-pre` owned by `REM-033`).
  - `VictoryEvaluator`: adds `SideForceAccounting` and `summarize_forces()`; concealed/dispersed units cede overt objective control; `CONCEALED` units are NOT counted as destroyed (`_check_force_destroyed`) and receive `0.5` covert survival weight in `evaluate_force_advantage()`; terminally `DISPERSED` units count as neutralized (`0.0` survival weight).
  - FastAPI / `RunManager`: adds `MapUnitFrame.concealment_state: str = "active"` (compact key `"cs"` when non-active), overt active progress counts, and `"concealed"`/`"dispersed"` fields in `result["sides"]` when concealment is enabled or non-zero (preserving exact 4-key dicts on non-concealment runs).
- **v119 `TYPED_ATOMIC` checkpointing & aggregation coherence (`context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`)**:
  - Registers `population_manager` and upgrades both `population_manager` and `unconventional_engine` to `CheckpointOwnerDisposition.TYPED_ATOMIC` while keeping `_CHECKPOINT_VERSION == 119`.
  - Cross-validates live unit roster, `MoraleRuntime` states (forbidding `CONCEALED`+`ROUTED`/`SURRENDERED` or `CONCEALED`+`UnitStatus != ACTIVE` split-brain), elapsed chronology, planned duration bounds, `config_fingerprint`, and live `PopulationManager` bounds/density/region consistency atomically on both capture and restore.
  - Moves `unconventional_engine` to `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` (failing closed when `concealment_enabled=True` or records exist, allowing disabled/empty) and registers `population_manager` as global-compatible.

---

## 2. Authoritative Military Doctrine and Mathematical Basis

Full derivations, dimensional checks, and parameter tables are documented in [guerrilla-concealment-lifecycle.md §2](../specs/guerrilla-concealment-lifecycle.md).

### Tier 1 — Military Doctrine and International Standards
- **FM 3-24 / MCWP 3-33.5**, *Insurgencies and Countering Insurgencies* (HQ Department of the Army / USMC, May 2014, Ch. 4–5 & 7): Insurgents disengage under adverse attrition by blending into civilian populations, ceding overt ground control to survive and reconstitute, while COIN forces uncover hidden cells through close-proximity population screening and civil intelligence.
- **JP 3-24**, *Counterinsurgency* (Joint Chiefs of Staff, April 2018, Ch. II–III): Urban/populated sanctuaries, cyclic reconstitution, and population-centric COIN screening dynamics.
- **UN Statistical Commission (March 2020)**, *A Recommendation on the Method to Delineate Cities, Urban and Rural Areas for International Statistical Comparisons* (*Degree of Urbanisation*, Level 1): Grounds `min_population_density_per_km2 = 300.0` (semi-dense populated cluster) and `saturation_population_density_per_km2 = 1500.0` (dense urban core).

### Tier 2 — Operational Analysis & Search Theory
- **J. T. Quinlivan (1995)**, *"Force Requirements in Stability Operations"*, *Parameters* 25(4):59–69 (RAND): Grounds the `screening_force_density_reference_per_1000 = 20.0` security-force-per-1,000-residents reference density.
- **B. O. Koopman (1946/1980)**, *Search and Screening*, & **A. R. Washburn (2002)**, *Search and Detection*: Grounds the tick-size-invariant continuous-time exponential screening discovery hazard $P_{\text{disc}}(\Delta t) = -\mathrm{expm1}(-\lambda \cdot \Delta t / 3600)$ (verified exact to `< 1e-12` across `5 s` vs `3600 s` ticks).
- **D. Galula (1964)**, *Counterinsurgency Warfare: Theory and Practice*, & **C. Paul et al. (RAND, 2013)**, *Paths to Victory*: Grounds population disposition multipliers (hostile/sympathetic populations favor blending and impede COIN screening; friendly populations favor COIN screening and impede blending).

---

## 3. Production Red-to-Green Evidence

### Before Phase 119 (`f86941f` baseline)
- `ScenarioLoader` wired `CivilianManager` (missing `density_at()`) onto `ctx.population_manager`.
- `battle_engagement_executor.py` queried nonexistent `ctx.population_engine.get_density_at(...)` and raised `UnsupportedGuerrillaBlendError` whenever a guerrilla attempted to blend in a populated area.
- `unconventional_engine` was classified `LEGACY_CLONE` in `context_checkpoint.py`, and `population_manager` was unregistered in `_CONTEXT_STATE_ENGINE_NAMES`.

### After Phase 119
Factory-built production sessions (`SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`) and FastAPI (`POST /api/runs/from-config`) prove every REM-032 control on realistic modern COIN engagements (`us_rifle_squad` vs `insurgent_squad` inside an authored `2,000 people/km²` urban population zone):

- **Fail-closed loader preflight**: Enabled concealment without `population` or without `enable_unconventional_warfare=True`, out-of-bounds population zones, unknown `sympathetic_side`, and misplaced keys all raise `ValueError` prior to RNG allocation; disabled scenarios without `population` cleanly bind `ctx.population_manager = None`.
- **Enabled vs disabled control**: With `concealment.enabled=True`, the guerrilla blends on casualty attrition (`GuerrillaConcealedEvent`, `population_density_per_km2=2000.0`, `region_id="urban_core"`), preserves `UnitStatus.ACTIVE` and `MoraleState.STEADY` with zero `MoraleStateChangeEvent` transitions. With `concealment.enabled=False`, zero concealment occurs and the unit falls back to physical retreat.
- **Populated vs unpopulated control**: Positioning the same guerrilla outside the urban zone (`density_per_km2 = 0.0`) emits `GuerrillaBlendFailedEvent(reason="below_density_threshold")` and executes physical retreat away from Blue.
- **FOW severance, targeting exclusion, movement, objective & victory accounting**: Blending terminates a sole-guerrilla battle as `"disengaged"` (or keeps multi-unit battles active while Blue retargets overt enemies), transitions the FOW track to `TrackStatus.LOST`, purges contacts/witnesses/observer supports from `FogOfWarManager`, halts overt movement (`speed == 0.0`), cedes overt `urban_obj` control to Blue, and preserves `CONCEALED` survivors from `force_destroyed` while neutralizing `DISPERSED` units.
- **Reconstitution, COIN discovery, & terminal dispersal**: Logical-time Step `5d` drives all three post-concealment transitions (`CONCEALED -> RE_EMERGED`, `CONCEALED -> DISCOVERED` strictly on `ModuleId.POPULATION` RNG with post-discovery exposure window, and `CONCEALED -> DISPERSED` on catastrophic casualties).
- **FastAPI exposure & `SIDE_FOW` non-leakage**: `POST /api/runs/from-config` exposes `GuerrillaConcealedEvent` via `/events`, `concealment_state="concealed"` with `status=ACTIVE` and `morale=STEADY` on `/frames?scope=PRIVILEGED_ENGINE`, `"concealed"`/`"dispersed"` in `result["sides"]["red"]`, and **zero tracks / zero enemy leak** on `/frames?scope=SIDE_FOW&side=blue` after concealment.
- **v119 `TYPED_ATOMIC` continuation, cross-process invariance, & rollback**: Fresh and in-place restores from mid-concealment v119 checkpoints match uninterrupted controls byte-for-byte across all three branches (`RE_EMERGED`, `DISCOVERED`, `DISPERSED`); `PYTHONHASHSEED=1` vs `999` subprocess runs produce identical **107,471-byte** v119 checkpoints (`SHA-256 a5a27f1f1bb815995647dcdb7d887ceed1c563061b2c3bcf2fed689eef4fcf63`); all **26** tamper/split-brain payloads (including `MoraleRuntime=ROUTED`, `UnitStatus=ROUTING`/`DESTROYED`, `DISPERSED` `unit_incapacitated` while `ACTIVE`, `DISPERSED` `catastrophic_dispersal` while `DESTROYED`, `CONCEALED` `entered_time_s < last_transition_time_s`, `CONCEALED` `blend_cooldown_until_s != re_emerge_due_time_s`, `CONCEALED` `blend_position != live_unit.position`, non-guerrilla `unit_type` record forgery, low/mismatched population density, OOB position, region mismatch, chronology/duration tampering, raster/boundary tampering, and legacy payload rejection) fail closed atomically with zero live state mutation.

---

## 4. Implementation Summary

### Files Added / Modified (32 files, strictly within `#102` file ownership)

- **Production Core & Terrain (3)**:
  - `stochastic_warfare/combat/concealment.py` *(new)*: `ConcealmentState`, `GuerrillaConcealmentConfig`, `UnconventionalScenarioConfig`, five lifecycle events, `GuerrillaConcealmentRecord`, `GuerrillaBlendOutcome`, `ConcealmentRestorePlan`, `GuerrillaConcealmentManager` (blend probability, Koopman-Washburn/Quinlivan screening hazard, atomic EventBus rollback, `TYPED_ATOMIC` staging/commit).
  - `stochastic_warfare/combat/unconventional.py`: Composes `GuerrillaConcealmentManager`, removes `UnsupportedGuerrillaBlendError`, implements `TYPED_ATOMIC` `get_state()`/`stage_state()`/`commit_state()`/`set_state()` (`schema_version=1`).
  - `stochastic_warfare/terrain/population.py`: `PopulationZoneConfig`, `PopulationScenarioConfig`, `PopulationQueryResult`, `PopulationManagerStatePlan`, `PopulationManager.from_scenario_config()`, `extent`, OOB-safe `contains()`/`density_at()`/`query_at()`, `raster_fingerprint()`, and `TYPED_ATOMIC` `stage_state()`/`commit_state()`/`set_state()`.
- **Simulation Engine, Detection, Targeting, Victory, & Checkpointing (15)**:
  - `stochastic_warfare/simulation/scenario_config.py`: `population` & `unconventional` fields, misplaced-key rejections, terrain-bounds, `sympathetic_side`, and fail-closed `enable_unconventional_warfare` + `population` coupling.
  - `stochastic_warfare/simulation/scenario_loader.py`: `_preflight_population_and_concealment()`, removed bogus `CivilianManager` binding on `ctx.population_manager`, wired production `PopulationManager` and `UnconventionalWarfareEngine(..., config_concealment=..., population_rng=...)`.
  - `stochastic_warfare/detection/fog_of_war.py`: `concealed_target_ids` handling in `update_with_receipt` / `_execute_update_with_receipt` and `purge_concealed_contacts()`, cleanly transitioning dropped tracks to `TrackStatus.LOST` while pruning contacts, witnesses, and observer supports.
  - `stochastic_warfare/simulation/tactical_targeting.py`: `invalidate_prepared_interval()` for non-battle FOW purge coherence.
  - `stochastic_warfare/simulation/battle_executor_contracts.py`: Typed `PopulationDensityOwner` capability (`population_manager`, including `extent`), `unconventional_engine` on `BattleTargetingRuntime`, and `record_cumulative_casualties()`.
  - `stochastic_warfare/simulation/battle_engagement_executor.py`: Replaced `UnsupportedGuerrillaBlendError` and both `population_engine.get_density_at` lookups; canonicalized guerrilla blend traversal; guarded same-tick `pending_damage` incapacitation; suppressed retreat teleport during post-discovery exposure and blend cooldowns; clamped fallback physical retreat strictly inside terrain bounds; recorded direct-fire non-incapacitating guerrilla casualties when concealment is enabled.
  - `stochastic_warfare/simulation/battle_movement_executor.py` & `stochastic_warfare/simulation/campaign.py`: Excluded `CONCEALED`/`DISPERSED` units from overt movement (`MovementReason.INACTIVE`) and enemy engagement lists.
  - `stochastic_warfare/simulation/battle.py`: Non-morale concealment exclusion in engagement detection, active enemies, LOD staging, FOW interval inputs, post-discovery `0.0` concealment exposure, targeting/revalidation (`NO_CONTACT`/`TARGET_INACTIVE`), battle termination (`"disengaged"`), and pre-filtering units passed into `_execute_morale` (leaving `_execute_morale` untouched).
  - `stochastic_warfare/simulation/engine.py`: Added Step `5d` (non-battle FOW purge + `update_concealment`), excluded concealed/dispersed units from `_forces_within_closing_range`, passed `ctx` to `check_battle_termination`, and conditionally passed `concealment_owner` to `VictoryEvaluator` only when `unconventional_engine is not None`.
  - `stochastic_warfare/simulation/victory.py`: Added `SideForceAccounting` and `summarize_forces()`; wired `concealment_owner` into objective control, `_check_force_destroyed`, and `evaluate_force_advantage`.
  - `stochastic_warfare/simulation/context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`, `recorder.py`: v119 `TYPED_ATOMIC` registration & cross-owner validation for `population_manager` and `unconventional_engine`, `EMPTY_ONLY` aggregation guard on `unconventional_engine`, and `GuerrillaDiscoveredEvent.discovering_unit_ids` tuple restoration.
- **API & Generated Transport Contract (4)**:
  - `api/schemas.py`, `api/run_manager.py`, `api/routers/runs.py`: `MapUnitFrame.concealment_state`, overt active progress counting, and conditional `"concealed"`/`"dispersed"` side summary fields.
  - `frontend/src/types/openapi.generated.ts`: Regenerated via `scripts/generate_openapi_types.py` so the frontend OpenAPI transport contract stays strictly synchronized with `MapUnitFrame.concealment_state`.
- **Tests (8)**:
  - `tests/unit/unconventional/test_guerrilla_concealment.py` *(new, 9 tests)*
  - `tests/integration/unconventional/test_guerrilla_concealment_lifecycle.py` *(new, 14 tests)*
  - `tests/integration/checkpoint/test_concealment_continuation.py` *(new, 32 tests)*
  - `tests/api/test_concealment_exposure.py` *(new, 1 test)*
  - Updated `tests/unit/unconventional/test_guerrilla_retreat.py`, `tests/unit/checkpoint/test_engine_registration.py`, `tests/unit/checkpoint/test_subsystem_state.py`, `tests/integration/morale/test_state_ownership.py`.
- **Documentation (2)**:
  - `docs/specs/guerrilla-concealment-lifecycle.md` *(new)*
  - `docs/devlog/phase-119.md` *(new)*

---

## 5. Scenario Evaluation Regression (`$evaluate-scenarios`)

Five representative shipped catalog scenarios (including all three unconventional/COIN scenarios plus combined-arms and air/FOW controls) were evaluated via `scripts/evaluate_scenarios.py --seed 42 --no-details`:

| Scenario | Status | Ticks | Casualties | Engagements | Moved | Issues |
|---|---|---:|---:|---:|---:|---:|
| `coin_campaign` | **OK** | 752 | 6 | 26 | 12/12 | 0 |
| `fallujah_phase_line_fran` | **OK** | 37 | 70 | 328 | 333/333 | 0 |
| `hybrid_gray_zone` | **OK** | 901 | 3 | 0 | 11/11 | 0 |
| `suwalki_gap` | **OK** | 108 | 21 | 94 | 13/39 | 0 |
| `bekaa_valley_1982` | **OK** | 45 | 7 | 27 | 46/65 | 0 |

All 5 scenarios completed with **0 issues** and zero regressions.

---

## 6. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Audited all 24 modified + 7 new files against `f86941f`; removed 6 unused imports, eliminated `getattr(ctx, ...)` violations in `battle_engagement_executor.py` (`test_battle_executor_boundaries.py` green), and kept `battle.py`/`engine.py` strictly scoped away from `REM-033` (`_execute_morale` and Step `5a-pre` untouched). Verdict: **CLEAN**.
- **`$validate-conventions`**: Static scan confirmed zero `import random` / `from random`, zero wall-clock calls (`time.time`/`datetime.now`/`utcnow`), zero `print()`, ENU meter coordinates, strict `extra="forbid"` + `allow_inf_nan=False` Pydantic models, and clean `ruff check` across all 29 Python files. Verdict: **CLEAN**.
- **`$audit-determinism`**: Verified strict `ModuleId.COMBAT` vs `ModuleId.POPULATION` RNG stream isolation (zero `ModuleId.MORALE` drift on blend), canonical sorted traversal over sides/units/zones/records, exact tick-size invariance of Koopman-Washburn screening hazard (`5 s` vs `3600 s` to `1e-12`), fresh & in-place v119 continuation across all 3 post-concealment branches, and cross-process `PYTHONHASHSEED=1` vs `999` byte-identical checkpoints (`107,471` bytes, `SHA-256 a5a27f1f1bb815995647dcdb7d887ceed1c563061b2c3bcf2fed689eef4fcf63`). Verdict: **DETERMINISTIC**.
- **`$cross-doc-audit`**: Reconciled `docs/specs/guerrilla-concealment-lifecycle.md` and `docs/devlog/phase-119.md` against source, tests, `scripts/validate_scenario_data.py` (0 claim deficits), `scripts/validate_docs_links.py`, and `mkdocs build --strict`. Shared registry updates are itemized below for coordinator landing.

---

## 7. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/combat/concealment.py` (`ConcealmentState`, `GuerrillaConcealmentConfig`, `UnconventionalScenarioConfig`, 5 lifecycle events, `GuerrillaConcealmentRecord`, `ConcealmentRestorePlan`); `stochastic_warfare/terrain/population.py` (`PopulationZoneConfig`, `PopulationScenarioConfig`, `PopulationQueryResult`, `PopulationManagerStatePlan`). |
| `L` (Loaded) | **Yes** | `stochastic_warfare/simulation/scenario_loader.py` (`_preflight_population_and_concealment()`, production `PopulationManager` & `UnconventionalWarfareEngine` wiring); verified by `scripts/validate_scenario_data.py` (52/52 scenarios, 8,390/8,390 units) and `TestScenarioLoaderPopulationPreflight` in `tests/integration/unconventional/test_guerrilla_concealment_lifecycle.py`. |
| `W` (Wired) | **Yes** | `battle_engagement_executor.py` -> `UnconventionalWarfareEngine.attempt_guerrilla_blend()` -> `FogOfWarManager` (`concealed_target_ids` + `purge_concealed_contacts`) -> `BattleManager` / `TacticalTargetingRuntime` / `DefaultBattleMovementExecutor` / `CampaignManager` -> `SimulationEngine` Step `5d` (`update_concealment`) -> `VictoryEvaluator` -> `RunManager` / FastAPI -> v119 `TYPED_ATOMIC` checkpoint (`context_checkpoint.py` / `runtime_context.py`). |
| `E` (Enabled/Disabled) | **Yes** | `TestConcealmentControls::test_enabled_vs_disabled_control_and_non_morale_integrity` and `TestScenarioLoaderPopulationPreflight` in `tests/integration/unconventional/test_guerrilla_concealment_lifecycle.py`; 5/5 shipped scenarios pass unchanged with default `unconventional.concealment.enabled=False`. |
| `X` (Exercised) | **Yes** | 56 new tests across `tests/unit/unconventional/test_guerrilla_concealment.py` (9), `tests/integration/unconventional/test_guerrilla_concealment_lifecycle.py` (14), `tests/integration/checkpoint/test_concealment_continuation.py` (32), and `tests/api/test_concealment_exposure.py` (1) exercising real production combat, FOW, targeting, victory, recorder, FastAPI, post-discovery/re-emergence/near-edge clamping, and v119 continuation (zero mocks). |
| `O` (Observable Outcome) | **Yes** | Paired enabled/disabled and populated/unpopulated controls, FOW contact/track severance and targeting exclusion, overt objective control cession, `force_destroyed` & `summarize_forces` accounting across `CONCEALED` vs `DISPERSED`, COIN screening discovery with pinned exposure window, reconstitution re-emergence without cooldown teleport, and near-edge terrain-clamped fallback retreat all produce verified observable outcome deltas without touching `MoraleRuntime` or `UnitStatus.ROUTING`. |
| `P` (Persisted / Exposed) | **Yes** | `tests/api/test_concealment_exposure.py` (`POST /api/runs/from-config`, `/events`, `/frames?scope=PRIVILEGED_ENGINE`, `/frames?scope=SIDE_FOW&side=blue`, `result["sides"]`), `scripts/generate_openapi_types.py --check` + `tests/api/test_openapi_frontend_contract.py` (7/7), `test_v119_fresh_and_inplace_continuation_across_concealment_branches` (3/3 branches), `test_cross_process_pythonhashseed_checkpoint_byte_invariance` (`107,471` bytes), 26-vector `test_v119_concealment_tamper_and_split_brain_fail_closed_atomically`, and `test_aggregation_fails_closed_when_concealment_enabled_and_allows_when_disabled`. |

---

## 8. Exact Verification Commands, Results, and Exclusions

All commands executed in the prepared `.venv` with `uv run --no-sync`:

1. `uv run --no-sync pytest tests/unit/unconventional/ tests/integration/unconventional/test_guerrilla_concealment_lifecycle.py tests/integration/checkpoint/test_concealment_continuation.py tests/api/test_concealment_exposure.py tests/api/test_openapi_frontend_contract.py tests/unit/simulation/test_engine_sigint_victory.py tests/contracts/serialization/test_battle_executor_boundaries.py -q -o addopts=`
   -> **113 passed** (0 failed, 0 skipped; covers all 56 new Phase 119 unit/integration/checkpoint/API tests, 26-vector tamper rollback, 3 post-discovery/re-emergence/near-edge regression tests, OpenAPI contract, engine victory backward compatibility, and AST executor boundaries).
2. `uv run --no-sync pytest tests/unit/population/ tests/unit/checkpoint/ tests/unit/combat/test_unconventional_warfare_depth.py tests/integration/checkpoint/test_catalog_revision.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/targeting/test_availability_aware_selection.py tests/integration/morale/test_state_ownership.py tests/integration/runtime/test_scripted_actions.py tests/unit/simulation/test_scenario_wiring.py tests/unit/detection/ tests/api/test_fog_of_war.py tests/api/test_targeting_exposure.py tests/api/test_morale_exposure.py -q -o addopts=`
   -> Verified clean across all touched checkpoint, morale, targeting, detection, and API suites (0 failed).
3. `uv run --no-sync pytest tests/api/test_integrity_contract.py -k "not test_api_override_changes_outcome_and_is_deterministic" -v -o addopts=`
   -> **23 passed, 1 deselected in 16.35s** (note: `test_api_override_changes_outcome_and_is_deterministic` has a pre-existing `f86941f` assertion mismatch at `frames_json` `privileged_selection_provenance.selection_mode` `'closest'` vs `'nearest'` from Phase 130 `REM-043`; all `WEAPONS_HOLD` `side_summaries`, `MoraleStateChangeEvent`, and `final_blue_morale` assertions in that test were verified passing independently).
4. `uv run --no-sync python scripts/generate_openapi_types.py --check` -> **exit 0** (`OpenAPI transport types are current`).
5. `uv run --no-sync ruff check` across all 29 touched/new Python files -> **All checks passed!** (exit 0).
6. `uv run --no-sync python scripts/validate_scenario_data.py` -> **PASSED** (`51` sensors, `184` units, `442/442` registry keys, `11` constellations, `3` ASAT weapons, `52` scenarios, `8,390/8,390` initial units, `1,128/1,128` overrides, `0` errors, `0` warnings, `0` claim audit deficits).
7. `uv run --no-sync python scripts/validate_test_evidence.py` -> **exit 0**.
8. `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess checkpoint check -> **EXACT MATCH (`107,471` bytes, `SHA-256 a5a27f1f1bb815995647dcdb7d887ceed1c563061b2c3bcf2fed689eef4fcf63`)**.
9. `scripts/evaluate_scenarios.py --seed 42 --no-details` on `coin_campaign`, `fallujah_phase_line_fran`, `hybrid_gray_zone`, `suwalki_gap`, `bekaa_valley_1982` -> **5/5 OK, 0 issues**.
10. `uv run --no-sync python scripts/validate_docs_links.py` & `uv run --no-sync mkdocs build --strict --site-dir /tmp/phase119-docs-site` -> **exit 0** (cleaned up `/tmp/phase119-docs-site`).
11. `git diff --check f86941f` -> **exit 0**.

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), frontend `npm` build/typecheck (`frontend/node_modules` is not installed in this isolated share worktree; OpenAPI transport parity is proven via `scripts/generate_openapi_types.py --check` and `tests/api/test_openapi_frontend_contract.py`), full 52-scenario evaluation sweep, and Monte Carlo studies were not run in this worker slice.

---

## 9. Residual Limitations

1. **Shipped scenario YAMLs retain default `unconventional.concealment.enabled = False`**: All 52 shipped scenarios keep default disabled concealment (`population = None`) to preserve shipped baselines; authoring urban population layers onto `coin_campaign` or historical urban COIN scenarios is follow-up scenario-design work.
2. **Co-located civilian casualty coupling**: `PopulationManager` supplies authoritative density and disposition queries for guerrilla concealment and normalized human-shield ROE scaling; modeling explicit civilian casualties or dynamic population displacement remains outside Phase 119 scope.
3. **Covert infiltration movement while concealed**: Concealed guerrillas remain anchored at their blend neighborhood (`speed = 0.0`) until reconstitution re-emergence or COIN screening discovery; subterranean tunnel / covert cell relocation across districts is deferred to future irregular-warfare work.

---

## Postmortem

### Verdict
- **Scope**: On target — all Phase 119 / `REM-032` requirements delivered strictly within `#102` file ownership; `_CHECKPOINT_VERSION` preserved at `119`; `BattleManager._execute_morale` and `SimulationEngine` Step `5a-pre` untouched for clean sequential landing alongside `REM-033`; zero edits to forbidden shared registries.
- **Quality**: High — Tier 1/Tier 2 sourced doctrine and tick-size-invariant math (FM 3-24, JP 3-24, UN Degree of Urbanisation 2020, Quinlivan 1995, Koopman 1946/1980, Washburn 2002), strict Pydantic v2 validation (including `strict=True` JSON list compatibility), atomic EventBus rollback, `TrackStatus.LOST` FOW/IntelFusion coherence, 20-vector v119 tamper/split-brain rollback, and zero lint/data/docs defects.
- **Integration**: End-to-end proven through `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> BattleManager -> DefaultBattleEngagementExecutor -> UnconventionalWarfareEngine -> GuerrillaConcealmentManager -> PopulationManager -> FogOfWarManager -> TacticalTargetingRuntime -> VictoryEvaluator -> EventRecorder -> FastAPI /api/runs/from-config`.
- **Action items for coordinator landing** (shared registry files intentionally untouched by worker):
  1. `docs/remediation-backlog.md`: update `REM-032` summary row and `## REM-032` section to **Closed** in Phase 119 (`D=Yes, L=Yes, W=Yes, E=Yes, X=Yes, O=Yes, P=Yes`) linking `[Phase 119 postmortem](devlog/phase-119.md#postmortem)`.
  2. `docs/development-phases-block13.md`: update `## Phase 119 - Guerrilla Concealment State Integrity` status from **Not started** to **Complete** (`REM-032` closed).
  3. `docs/devlog/index.md`: add Phase 119 entry linking `[phase-119.md](phase-119.md)`.
  4. `mkdocs.yml`: add `- Guerrilla Concealment Lifecycle: specs/guerrilla-concealment-lifecycle.md` under Specs navigation and `- Phase 119: devlog/phase-119.md` under Devlog navigation (as appropriate).
  5. `docs/specs/checkpoint-state.md`: record `unconventional_engine` and `population_manager` under `TYPED_ATOMIC` inside v119.

### What Went Well
- Keeping `UnitStatus` at its 5 existing members and isolating concealment inside `GuerrillaConcealmentManager` preserved 100% compatibility with `MoraleRuntime._status_value_is_compatible` and `tests/unit/entities/test_entity_base.py`.
- Pre-filtering `combat_excluded_unit_ids()` out of the arguments passed into `BattleManager._execute_morale` prevented same-tick morale mutations on newly concealed units without touching `_execute_morale` (zero merge conflict with `REM-033`).
- Real end-to-end production tests caught four genuine integration edge cases before handoff that unit tests alone would have missed.

### Surprises and Course Corrections
- **`IntelFusionEngine` monotonic `fow_track_counters` invariant**: Deleting a concealed target's track via `tracks.pop()` broke `IntelFusionEngine.stage_state()` ("FOW track counter has no issued tracks"). Transitioning the dropped contact's track to `TrackStatus.LOST` (matching `StateEstimator.manage_tracks()`) while popping the contact from `world_view.contacts`, witnesses, and observer supports satisfied both `FogOfWarManager` and `IntelFusionEngine` checkpoint invariants identically.
- **Second hidden `population_engine.get_density_at` lookup**: Alongside the guerrilla disengage path, human-shield ROE evaluation in `battle_engagement_executor.py` also queried nonexistent `_pop_eng.get_density_at(...)`; migrating it to normalized `_pop_mgr.density_at(...)` eliminated the `NameError` and grounded human-shield scaling on real `people/km²` density.
- **Direct-fire casualty accumulation for modern guerrilla disengage**: Modern direct-fire hits (`0 < damage_fraction < dis_thresh`) previously left `_cumulative_casualties` at `0` when automatic medical was disabled; recording non-incapacitating direct-fire guerrilla casualties when concealment is enabled made modern COIN disengage/blend genuinely reachable through production combat, while guarding against same-tick `pending_damage` incapacitation prevented `CONCEALED`+`DESTROYED` split-brain.
- **Pydantic v2 `strict=True` JSON validation on `PopulationScenarioConfig.zones`**: FastAPI `/api/runs/from-config` validates incoming JSON with `strict=True`, rejecting JSON `list` against bare `tuple[...]`; adding a `mode="before"` list-to-tuple validator preserved frozen immutability while passing strict API validation.

### Guardrails for Future Phases
- Never `pop()` FOW tracks out of `IntelFusionEngine._tracks`; always mark dropped tracks `TrackStatus.LOST` and remove only the active contact from `world_view.contacts` plus its witnesses and observer supports.
- Never let a unit marked for non-`ACTIVE` status in `pending_damage` enter `ConcealmentState.CONCEALED` in the same engagement pass.
- Any new scenario config collection using `tuple[...]` on a frozen Pydantic v2 model must coerce `list -> tuple` in a `mode="before"` validator so `strict=True` FastAPI endpoints accept JSON arrays cleanly.
