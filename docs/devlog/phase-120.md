# Phase 120: Surrender and POW Lifecycle Integrity (`REM-033`)

## Why this phase exists

Phase 113 (`REM-019`) unified morale ownership under `MoraleRuntime` and explicitly rejected the partial `RoutEngine.process_surrender()` bypass because it could not atomically commit authoritative morale state, unit status, active route removal, real captor provenance, or prisoner-of-war (POW) sustainment and guarding. Meanwhile, `PrisonerEngine` existed only as an uninstantiated standalone module outside `ScenarioLoader`, `SimulationContext`, `BattleManager`, `SimulationEngine`, `StockpileManager`, checkpoints, and API summaries.

Phase 120 closes `REM-033` by introducing:

1. **One typed atomic surrender transaction** (`MoraleRuntime` + runtime-owned `PrisonerEngine` on `ModuleId.LOGISTICS`) committing `ROUTED -> SURRENDERED`, `UnitStatus.SURRENDERED`, `Unit.speed = 0.0`, active route removal, exact living personnel disposition, real proximity- and capability-backed captor provenance (never fabricating a captor from an arbitrary opposing side), and POW group creation atomically with full dual-owner and dual-RNG (`MORALE` + `LOGISTICS`) rollback on any pre-notification failure.
2. **Tier 1 doctrinally sourced POW lifecycle** (`FM 3-63`, `FM 3-19.40`, `ATP 3-39.10`, `ATP 4-41`, `ATP 4-44`, `ATP 4-90`, `Geneva Convention III (1949)` Art. 4/19/26/91/118, and Ross continuous-time competing-risk exponential thinning): processing (`2.0 h`), tactical holding & reachable-depot automatic evacuation (`12.0 h`), explicit custody transfer (`transfer_custody()`) & repatriation (`release()`), guard-to-prisoner ratio (`1:10`) deducting combat readiness/force-ratio strength and accruing guard fatigue (`0.02 / hr`), Class I `ration_mre` (`0.125/hr`) and `water_potable` (`0.2375 L/hr`, `2x` at `>= 35 C`) debited from `StockpileManager` before `LogisticsRuntime._resupply()`, and tick-rate-invariant continuous-time escape hazard on `ModuleId.LOGISTICS`.
3. **v119 `TYPED_ATOMIC` checkpointing and `REM-016` aggregation integrity** (`_CHECKPOINT_VERSION == 119` preserved): `prisoner_engine` registered in `_CONTEXT_STATE_ENGINE_NAMES` and `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (`schema_version = 2`, no RNG mirror), cross-validated against `MoraleRuntime`, `units_by_side`, and `clock.elapsed`, and classified in `EMPTY_ONLY_AGGREGATION_OWNER_NAMES`.
4. **Recorder and FastAPI observability**: authoritative-timestamped `MoraleStateChangeEvent`, `SurrenderEvent`, `PrisonerCapturedEvent`, `PrisonerTransferredEvent`, `PrisonerEscapedEvent`, `PrisonerReleasedEvent`, and `PrisonerSupplyShortfallEvent` recorded through `SimulationRecorder`, `summary["prisoners"]` exposed on `GET /api/runs/{id}` (preserving the backward-compatible 4-key `summary["sides"]` contract), and `capturing_side`/`side_captured` filtering on `GET /api/runs/{id}/events?side=...`.

Full contract and equations live in [Surrender and POW Lifecycle Integrity Contract](../specs/surrender-pow-lifecycle.md).

## Initial red evidence (clean `5335c74`)

Before modifying production code on clean `main` (`5335c74`), the initial production-path surrender/POW tests in `tests/integration/morale/test_surrender_pow_lifecycle.py` failed as expected:

```bash
uv run --no-sync pytest tests/integration/morale/test_surrender_pow_lifecycle.py -q --tb=short -o addopts=
# 2 failed in 5.57s
# AttributeError: 'SimulationContext' object has no attribute 'prisoner_engine'
```

## Implementation summary

### Morale & Event Contracts

- `stochastic_warfare/morale/state.py`: Added `MoraleTransitionCause.SURRENDER = "surrender"`.
- `stochastic_warfare/morale/events.py`: Enriched `SurrenderEvent` with backward-compatible fields (`capturing_unit_id`, `personnel_surrendered`, `personnel_escaped`, `prisoner_group_id`, `logical_time_s`).
- `stochastic_warfare/morale/rout.py`: Preserved explicit fail-closed rejection on `RoutEngine.process_surrender()` prior to any RNG, route, record, status, or event mutation; updated diagnostics to direct callers to `PrisonerEngine.execute_surrender` + `MoraleRuntime`.
- `stochastic_warfare/morale/runtime.py` & `stochastic_warfare/morale/__init__.py`: Added `MoraleSurrenderPlan`, `prepare_surrender()`, `commit_surrender()`, `rollback_surrender()`, `check_transition_or_defer_surrender()`, and `allow_surrender: bool = False` default on `check_transition()` (clamping un-captured `ROUTED -> SURRENDERED` draws to `ROUTED`).
- `stochastic_warfare/logistics/events.py`: Enriched `PrisonerCapturedEvent` and `PrisonerTransferredEvent`; added `PrisonerEscapedEvent`, `PrisonerReleasedEvent`, and `PrisonerSupplyShortfallEvent`.

### Runtime-Owned `PrisonerEngine` (`stochastic_warfare/logistics/prisoners.py`)

- Added `PrisonerStatus` (`UNPROCESSED`, `PROCESSING`, `HELD`, `EVACUATED`, `RELEASED`, `ESCAPED`), strict frozen `PrisonerConfig` (`extra="forbid"`, `allow_inf_nan=False`), `unit_can_capture()`, `select_capturing_unit()`, `SurrenderRecord`, enriched `PrisonerGroup`, `_SurrenderIntakePlan`, `SurrenderTransactionResult`, and `PrisonerRestorePlan`.
- Implemented `PrisonerEngine.execute_surrender()` orchestrating two-phase commit across `MoraleRuntime` and `PrisonerEngine`, conserving exact living personnel ($N_0 + k_{\text{evade}} = L$), rewinding both `MORALE` and `LOGISTICS` RNG streams and restoring `MoraleRuntime` / `Unit.status` / `Unit.speed` / active rout on any pre-notification error, and publishing ordered post-commit events (`MoraleStateChangeEvent`, `SurrenderEvent`, and `PrisonerCapturedEvent` when $N_0 > 0$) via `EventBus.publish_collecting`.
- Implemented guard strength queries (`prisoners_held_by`, `guards_required_for_unit`, `assigned_guards_for_unit`, `available_combat_personnel`, `guard_coverage_for_unit`, `guard_readiness_factor`), per-interval `update()` (guard-duty fatigue, Class I `ration_mre` + `water_potable` debit from `StockpileManager`, continuous-time `Binomial(N, 1 - exp(-lambda * dt_h))` escape on `ModuleId.LOGISTICS`, and reachable same-side operational depot auto-evacuation), `evacuate()`, `transfer_custody()`, `release()`, `summary()`, and v119 `TYPED_ATOMIC` `get_state()` / `validate_live_bindings()` / `stage_state()` / `commit_state()` / `set_state()` (`schema_version = 2`).

### Production Simulation, Checkpoint, Aggregation, and API Wiring

- `stochastic_warfare/simulation/scenario_loader.py`: Constructed runtime-owned `PrisonerEngine(bus, logistics_rng, config=PrisonerConfig(), runtime_owned=True)` in `_create_engines()` and injected it into `SimulationContext.prisoner_engine`.
- `stochastic_warfare/simulation/battle.py`: Strictly inside `_execute_morale()`, weighted active unit contributions by `guard_readiness_factor` when tactical POWs are held, routed `ROUTED` units with an eligible nearby opposing captor through `check_transition_or_defer_surrender()` + `prisoner_engine.execute_surrender()`, and enforced `allow_surrender=False` whenever no eligible captor is within `capture_radius_m`.
- `stochastic_warfare/simulation/engine.py`: Strictly at step `5a-pre` inside `_step_interval()` (immediately before `logistics_runtime.update()`), invoked `ctx.prisoner_engine.update(...)` once per logical tick across all resolutions (`STRATEGIC`/`OPERATIONAL`/`TACTICAL`) with zero-RNG neutrality when no active POWs exist.
- `stochastic_warfare/simulation/context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`: Registered `"prisoner_engine"` in `_CONTEXT_STATE_ENGINE_NAMES`, `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES`, and `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` (`groups`, `surrender_records`) while preserving `_CHECKPOINT_VERSION == 119`; added `LOGISTICS` RNG identity validation, live capture validation, atomic restore staging/commit, and bounded versionless legacy checkpoint migration (rejecting omitted `prisoner_engine` whenever any unit is `SURRENDERED`).
- `api/run_manager.py` & `api/routers/runs.py`: Exposed `summary["prisoners"] = prisoner_engine.summary()` (including `surrendered_units_by_side`) while preserving the 4-key `summary["sides"]` contract, and added `capturing_side`/`side_captured` matching to `GET /api/runs/{id}/events?side=...`.

## Gate audits

- **`$validate-conventions` (`PASS`)**: Zero `random`, `RandomState`, `default_rng`, `time.time`, `datetime.now`, `datetime.min` fabrication, or `print()` calls in touched production code; strict `extra="forbid"` frozen `PrisonerConfig`; explicit `ModuleId.LOGISTICS` / `ModuleId.MORALE` isolation; zero circular DAG imports (`logistics` depends downstream of `morale`); `ruff check` passed on all 22 touched Python files.
- **`$audit-determinism` (`DETERMINISTIC`)**: All iterations over groups, records, holders, crew members, captor candidates, and depot paths use canonical sorted keys; scenarios without surrenders consume zero `ModuleId.LOGISTICS` RNG steps; `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` cross-process replay across surrender, Class I draw, and rear-depot evacuation of 20 POWs produces byte-identical **156,202-byte** v119 checkpoints (`SHA-256 4a17e4cb53af0725e6be3d2a7eb04cfeaf9043f1afc7e136475645d6facc8e9f`).
- **`$evaluate-scenarios`**: Verified 7 representative shipped and logistics scenarios remain `UNCHANGED` vs clean `5335c74` baseline (`0` issues):

| Scenario | Seed | Baseline (`5335c74`) | Phase 120 (`REM-033`) | Classification |
|---|---:|---|---|---|
| `test_campaign_logistics` | 42 | `157 ticks, 8 cas, 17 eng, 9/9 moved, issues=[]` | `157 ticks, 8 cas, 17 eng, 9/9 moved, issues=[]` | `UNCHANGED` |
| `test_campaign_logistics` | 43 | `153 ticks, 7 cas, 12 eng, 9/9 moved, issues=[]` | `153 ticks, 7 cas, 12 eng, 9/9 moved, issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 42 | `51 ticks, 16 cas, 65 eng, 13/39 moved, issues=[]` | `51 ticks, 16 cas, 65 eng, 13/39 moved, issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 43 | `60 ticks, 16 cas, 64 eng, 13/39 moved, issues=[]` | `60 ticks, 16 cas, 64 eng, 13/39 moved, issues=[]` | `UNCHANGED` |
| `73_easting` | 42 | `360 ticks, 1 cas, 0 eng, 21/71 moved, issues=[]` | `360 ticks, 1 cas, 0 eng, 21/71 moved, issues=[]` | `UNCHANGED` |
| `bekaa_valley_1982` | 42 | `46 ticks, 9 cas, 52 eng, 46/65 moved, issues=[]` | `46 ticks, 9 cas, 52 eng, 46/65 moved, issues=[]` | `UNCHANGED` |
| `cambrai` | 42 | `OK` | `180 ticks, 2 cas, 0 eng, 7/10 moved, issues=[]` | `OK` (0 issues) |

- **`$simplify` (`READY AFTER IN-SCOPE FIXES`)**: Self-review identified and fixed:
  1. Preserved backward-compatible 4-key `summary["sides"]` schema in `api/run_manager.py` (preventing regression in `tests/api/test_integrity_contract.py`) while exposing per-side surrendered counts in `summary["prisoners"]["surrendered_units_by_side"]`.
  2. Synchronized every backticked symbol and checkpoint migration rule in `docs/specs/surrender-pow-lifecycle.md` verbatim against implementation (`_SurrenderIntakePlan`, `_commit_surrender_intake`, `_step_interval`, versionless synthesis semantics, and pre-existing `SURRENDERED` target compatibility with `test_time_on_target_continuation.py`).
  3. Removed 6 unused imports across `prisoners.py`, `test_prisoners.py`, and `test_surrender_continuation.py`, and aligned `@pytest.mark.test_evidence` annotations strictly to `scripts/validate_test_evidence.py` candidates.
  4. Hardened `_parse_surrender_record` and `stage_state` against empty-list (`[]`) member-ID tampering on `captured_member_ids`, `escaped_member_ids`, and linked group `held_member_ids`, and moved `morale_rng_rollback_state` restoration to cover prevalidation failures in `execute_surrender` (verified via 15-case tamper matrix and prevalidation rollback unit tests).

## Verification evidence

All commands executed via `uv run --no-sync` on the finalized tree (branched from clean `main` `5335c74`):

```bash
uv run --no-sync pytest \
  tests/unit/logistics/test_prisoners.py \
  tests/unit/logistics/test_logistics_events.py \
  tests/unit/morale/ \
  tests/unit/checkpoint/ \
  tests/unit/combat/test_unconventional_warfare_depth.py \
  tests/unit/simulation/test_reinforcement_morale_wiring.py \
  tests/integration/morale/ \
  tests/integration/checkpoint/test_surrender_continuation.py \
  tests/integration/checkpoint/test_catalog_revision.py \
  tests/integration/checkpoint/test_aggregation_roundtrip.py \
  tests/integration/checkpoint/test_time_on_target_continuation.py \
  tests/integration/checkpoint/test_maintenance_continuation.py \
  tests/integration/checkpoint/test_era_contract.py \
  tests/api/test_integrity_contract.py \
  -q --tb=short -o addopts=
# 722 passed in 363.88s (0:06:03) (0 failed, 0 skipped, 0 warnings)

# Post-review focused re-verification after member-ID tamper & prevalidation RNG rollback hardening:
uv run --no-sync pytest \
  tests/unit/logistics/test_prisoners.py \
  tests/unit/morale/ \
  tests/unit/checkpoint/ \
  tests/integration/morale/ \
  tests/integration/checkpoint/test_surrender_continuation.py \
  tests/integration/checkpoint/test_catalog_revision.py \
  -q --tb=short -o addopts=
# 406 passed in 79.47s (0:01:19) (0 failed, 0 skipped, 0 warnings)

uv run --no-sync ruff check \
  api/run_manager.py api/routers/runs.py \
  stochastic_warfare/morale/__init__.py stochastic_warfare/morale/state.py \
  stochastic_warfare/morale/events.py stochastic_warfare/morale/rout.py \
  stochastic_warfare/morale/runtime.py stochastic_warfare/logistics/events.py \
  stochastic_warfare/logistics/prisoners.py \
  stochastic_warfare/simulation/context_checkpoint.py \
  stochastic_warfare/simulation/aggregation_state.py \
  stochastic_warfare/simulation/runtime_context.py \
  stochastic_warfare/simulation/scenario_loader.py \
  stochastic_warfare/simulation/battle.py stochastic_warfare/simulation/engine.py \
  tests/unit/logistics/test_prisoners.py tests/unit/morale/test_morale_runtime.py \
  tests/unit/morale/test_battle_runtime.py \
  tests/unit/checkpoint/test_engine_registration.py \
  tests/unit/checkpoint/test_subsystem_state.py \
  tests/integration/morale/test_surrender_pow_lifecycle.py \
  tests/integration/checkpoint/test_surrender_continuation.py
# All checks passed! (exit 0)

uv run --no-sync python scripts/validate_scenario_data.py
# PASSED (51 sensors, 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8390/8390 units, 0 errors, 0 warnings, 0 historical-claim deficits)

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (588 annotated_definitions, 512 annotation_scopes, 157 behavioral_oracle, 377 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/phase120-docs-site
# exit 0 (Documentation built in 3.52 seconds)

git diff --check 5335c74
# exit 0
```

### Exclusions and residual limitations

- Full repository disjoint partitions (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, full 52-scenario evaluation sweeps, and Monte Carlo historical backtests were not run in this scoped worker slice (note: full `tests/api/` ran earlier in the session with 790/791 passed prior to the 4-key `sides` preservation fix, after which `tests/api/test_integrity_contract.py` passed 100%).
- Strategic theater-level POW camp construction, diplomatic prisoner-exchange treaties, and re-forming escaped POWs into new combat units remain out of Phase 120 scope.

## Postmortem

**Verdict:** Complete. Every `REM-033` acceptance criterion and completion stage (`D/L/W/X/O/P = Yes`, `E = N/A`) is proven through production-path behavioral, negative/rollback, v119 `TYPED_ATOMIC` checkpoint/continuation, aggregation, determinism, and FastAPI exposure evidence on `5335c74`.

| Dimension | Verdict |
|---|---|
| Scope | On target; closed all Phase 120 / `REM-033` atomic surrender transaction, captor provenance, runtime-owned `PrisonerEngine`, Class I & guard burden, escape/transfer/evacuation/release lifecycle, `REM-016` aggregation, v119 `TYPED_ATOMIC` checkpointing, and recorder/API exposure requirements within strict file ownership |
| Quality | High; Tier 1 doctrinal and mathematical citations (`FM 3-63`, `FM 3-19.40`, `ATP 3-39.10`, `ATP 4-41`, `ATP 4-44`, `ATP 4-90`, `Geneva Convention III (1949)`, Ross competing-risk thinning), zero fabricated captors/POWs/timestamps, atomic dual-owner + dual-RNG rollback, zero ruff/convention/data/evidence/docs/link deficits |
| Integration | Proven end-to-end across `ScenarioLoader`, `MoraleRuntime`, `RoutEngine`, `PrisonerEngine`, `StockpileManager`, `LogisticsRuntime`, `BattleManager._execute_morale`, `SimulationEngine._step_interval`, `SimulationContext`, `AggregationState`, `SimulationRecorder`, `RunManager`, and FastAPI `/api/runs/{id}` + `/api/runs/{id}/events` |
| New deficits | None introduced; `_CHECKPOINT_VERSION == 119` preserved; existing Phase 113–126 checkpoint, TOT, maintenance, aggregation, era, and API integrity suites pass cleanly |
| Validation | 722-test boundary suite + 406-test post-review focused suite (0 failed, 0 skipped, 0 warnings), `ruff check` (22 files), `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `evaluate_scenarios.py` (7/7 OK, 0 issues), `PYTHONHASHSEED=1` vs `999` exact replay (`156,202` bytes), and `git diff --check 5335c74` all passed |
| Action items | Coordinator to land shared-registry updates (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`, and `docs/specs/checkpoint-state.md` adding `prisoner_engine` to v119 `TYPED_ATOMIC` + empty-only aggregation table) after `@verifier-w1` verification |

### Completion evidence matrix

| Stage | Status | Evidence locator |
|---|---|---|
| Declared | Yes | `MoraleTransitionCause.SURRENDER` (`morale/state.py`), enriched `SurrenderEvent` (`morale/events.py`), `MoraleSurrenderPlan` (`morale/runtime.py`), enriched `PrisonerCapturedEvent`/`PrisonerTransferredEvent` & new `PrisonerEscapedEvent`/`PrisonerReleasedEvent`/`PrisonerSupplyShortfallEvent` (`logistics/events.py`), and `PrisonerStatus`/`PrisonerConfig`/`SurrenderRecord`/`PrisonerGroup`/`_SurrenderIntakePlan`/`SurrenderTransactionResult`/`PrisonerRestorePlan` (`logistics/prisoners.py`); verified in `tests/unit/logistics/test_prisoners.py` and `tests/unit/morale/test_morale_runtime.py`. |
| Loaded | Yes | `ScenarioLoader._create_engines()` constructs runtime-owned `PrisonerEngine` on `ModuleId.LOGISTICS` and binds `SimulationContext.prisoner_engine` (`simulation/scenario_loader.py`, `simulation/runtime_context.py`); verified in `test_production_surrender_commits_morale_status_captor_and_pow_lifecycle` and `validate_scenario_data.py`. |
| Wired | Yes | `BattleManager._execute_morale()` routes eligible `ROUTED` surrenders through `check_transition_or_defer_surrender()` + `PrisonerEngine.execute_surrender()`, blocks captorless surrenders (`allow_surrender=False`), and weights battle force ratios by `guard_readiness_factor()`; `SimulationEngine._step_interval()` (`5a-pre`) ticks `PrisonerEngine.update()` into `StockpileManager` / `LogisticsRuntime`; `context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`, `api/run_manager.py`, and `api/routers/runs.py` wire persistence and exposure. |
| Enabled | N/A | Surrender and POW integrity is an always-on simulation invariant (`REM-033`), not an opt-in feature flag; scenarios without surrenders execute with zero `ModuleId.LOGISTICS` RNG perturbation (`evaluate_scenarios.py` 7/7 unchanged). |
| Exercised | Yes | Seeded `SimulationRuntimeFactory`/`SimulationEngine` runs exercise surrender, POW creation, Class I ration/water draw & depot resupply, guard fatigue & readiness deduction, in-custody escape on `LOGISTICS` RNG, custody transfer, reachable-depot auto-evacuation vs severed-route hold, release, and negative/rollback controls (`tests/integration/morale/test_surrender_pow_lifecycle.py`, `tests/unit/morale/test_battle_runtime.py`). |
| Outcome-affecting | Yes | Controlled production runs prove POW custody drains captor `ration_mre` & `water_potable`, increases rear depot Class I draw, deducts `available_combat_personnel` & degrades `CombatPowerCalculator` readiness/effective power until POWs are evacuated/transferred/released, accelerates escapes when unguarded or ration-starved, and blocks evacuation over severed supply routes. |
| Persisted/exposed | Yes | `prisoner_engine` registered as v119 `TYPED_ATOMIC` (`_CHECKPOINT_VERSION == 119`, `schema_version == 2`); fresh and in-place byte-identical continuation across active custody/evacuation, 15-case atomic split-brain tamper rejection matrix, `REM-016` empty-only aggregation guard, versionless legacy check, and `PYTHONHASHSEED=1` vs `999` exact replay (`156,202` bytes) verified in `tests/integration/checkpoint/test_surrender_continuation.py`; recorder events and FastAPI `GET /api/runs/{id}`, `/forces`, `/events`, `/narrative` verified in `test_recorder_and_fastapi_endpoints_expose_surrender_and_pow_lifecycle`. |
