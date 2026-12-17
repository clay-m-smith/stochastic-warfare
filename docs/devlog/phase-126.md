# Phase 126 / REM-039 - Automatic Maintenance & Spares Lifecycle Integrity

**Status:** Complete (pending coordinator backlog/roadmap/index landing)

**Base revision:** `8123865` (Wave 4 base including `REM-016` aggregation, `REM-020` typed logistics activity demand, and `REM-021` unified Class III/V stockpile authority)

## Why this phase exists

Before Phase 126 (`REM-039`), maintenance configuration, live loadout equipment, and Class IX spare-parts logistics operated as disconnected systems:

- `ScenarioLoader` instantiated `MaintenanceEngine` without registering any live unit loadouts (`Unit.equipment`, `WeaponInstance`, `SensorInstance`), leaving `MaintenanceEngine._records` empty in production runs unless a caller manually injected synthetic equipment IDs via `register_equipment()`.
- `SimulationEngine` (`engine.py:741-770,1688-1736`) ran `maintenance_engine.update()` and `complete_repairs()` without ever invoking `start_repair()`, flipped disconnected `equip.operational` booleans through `EventBus` handlers, and mutated unit status via raw `object.__setattr__(_u, "status", UnitStatus.DISABLED)` when readiness reached zero — severing depot resupply eligibility (`LogisticsRuntime._resupply()` requires `unit.status is UnitStatus.ACTIVE`) with no recovery path.
- `MaintenanceEngine.start_repair()` accepted a caller-supplied literal `spare_parts_available` float with no connection to `data/logistics/supply_items/class_ix.yaml` (`spare_parts_ground`, `spare_parts_aviation`, `spare_parts_naval`, `spare_parts_electronics`), `StockpileManager`, or `LogisticsRuntime` depot/route reachability.
- `maintenance_engine` was classified as `LEGACY_CLONE` in `context_checkpoint.py` and `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` in `aggregation_state.py`, so checkpoints could not cross-validate live equipment/weapon/sensor/mobility/Class IX reservation consistency, and active maintenance could not participate in `REM-016` aggregation/disaggregation.

Phase 126 closes `REM-039` by establishing one runtime-owned condition/readiness authority coupled end-to-end to real Class IX spares logistics, automatic repair prioritization/escrow/completion/cancellation/escalation, `REM-016` aggregation coordination, and v119 `TYPED_ATOMIC` checkpoints.

## Authoritative contract and doctrinal basis

Living specification: [`docs/specs/maintenance-lifecycle.md`](../specs/maintenance-lifecycle.md).

### Tier 1 military and reliability citations

| Modeling element | Contract rule | Authoritative source |
|---|---|---|
| Reliability hazard model | Exponential constant hazard $P(\text{fail in }\Delta t) = 1 - e^{-\Delta t / \text{MTBF}}$ (`base_mtbf_hours = 500.0`) or optional Weibull hazard $h(t) = (k/\eta)(t/\eta)^{k-1}$ (`k = 1.0` identical to exponential; typical military wear-out `k = 1.2-1.8`) | **MIL-HDBK-217F**, *Reliability Prediction of Electronic Equipment* (U.S. DoD, 2 Dec 1991; Notice 2, 28 Feb 1995), Section 5 & Annex B |
| Active repair duration | `repair_time_hours = 4.0` default, exclusively owned by `EraRuntimeContract` | **MIL-HDBK-472**, *Maintainability Prediction* (U.S. DoD, 24 May 1966; Notice 1, 12 Jan 1984), Procedures II & V |
| Environmental temperature stress | Ambient temperature $\ge 45.0\,^\circ\text{C}$ or $\le -20.0\,^\circ\text{C}$ divides effective MTBF by `environmental_stress_multiplier = 1.5` | **MIL-STD-810G**, *Environmental Engineering Considerations and Laboratory Tests* (U.S. DoD, 31 Oct 2008), Methods 501.5 & 502.5 |
| Deferred maintenance hazard | Exceeding `maintenance_due_fraction * mtbf` (`0.9 * mtbf`) transitions to `MAINTENANCE_DUE` and divides MTBF by `deferred_maintenance_multiplier = 2.0` | **FM 4-30.31**, *Recovery and Battle Damage Assessment and Repair* (HQDA, Sep 2006) & **ATP 4-33**, *Maintenance Operations* (HQDA, Jul 2019) |
| Class IX spares category/domain mapping | `SENSOR`, `COMMUNICATION`, `NAVIGATION`, `POWER` $\to$ `spare_parts_electronics` (`10 kg/kit`); mechanical/weapon/hull (`WEAPON`, `PROPULSION`, `PROTECTION`, `UTILITY`) map by `Domain`: `GROUND`/`AMPHIBIOUS` $\to$ `spare_parts_ground` (`50 kg/kit`), `AERIAL` $\to$ `spare_parts_aviation` (`30 kg/kit`), `NAVAL`/`SUBMARINE` $\to$ `spare_parts_naval` (`75 kg/kit`) | **ATP 4-33**, *Maintenance Operations* & **AR 750-1**, *Army Materiel Maintenance Policy* (HQDA), aligned to `data/logistics/supply_items/class_ix.yaml` |
| Readiness/deadline states & NMCS escalation | `OPERATIONAL`/`MAINTENANCE_DUE` = Mission Capable (`operational=True`, `condition > deadline_condition_threshold`); `AWAITING_PARTS` = NMCS (`operational=False`); `UNDER_REPAIR` = NMCM (`operational=False`, Class IX escrowed); `DEADLINE` = NMCS wait $\ge$ `parts_wait_deadline_hours` (`24.0 h` default) or interrupted by unit destruction/surrender | **DA PAM 750-8** (TAMMS Status Symbol X / NMCi), **AR 700-138** (FMC / NMCM / NMCS reporting), & **ATP 4-33** |
| Repair priority & concurrency | Priority tiers: (1) NMC `PROPULSION`/`WEAPON`/`POWER` (`DEADLINED_MOBILITY_FIREPOWER`), (2) NMC `SENSOR`/`COMMUNICATION`/`NAVIGATION` (`DEADLINED_SENSING_C2`), (3) NMC `PROTECTION`/`UTILITY` (`DEADLINED_PROTECTION_UTILITY`), (4) `MAINTENANCE_DUE` (`SCHEDULED_PMCS`), tie-broken deterministically by `(priority, fault_detected_time_hours, unit_id, equipment_id)` under `max_concurrent_repairs_per_unit = 1` | **AR 750-1** (UND 02/05 ahead of routine UND C) & **FM 4-30.31** (BDAR shoot/move prioritization) |

## Initial red evidence (clean `8123865`)

Before editing production code, running the initial 3-test production behavioral oracle on clean `8123865` failed 3/3 as expected:

```bash
uv run --no-sync pytest tests/integration/logistics/test_maintenance_lifecycle.py -q --tb=short -o addopts=
# 3 failed in 2.18s on clean 8123865:
# - test_automatic_registration_and_enabled_vs_disabled_controls:
#     pydantic_core._pydantic_core.ValidationError: logistics.maintenance Extra inputs are not permitted
# - test_parts_available_vs_unavailable_drives_class_ix_and_mobility_capability:
#     pydantic_core._pydantic_core.ValidationError: logistics.maintenance Extra inputs are not permitted
# - test_split_brain_maintenance_checkpoint_rejects_atomically:
#     pydantic_core._pydantic_core.ValidationError: logistics.maintenance Extra inputs are not permitted
```

## Implementation summary

- **Typed config (`stochastic_warfare/logistics/config.py`)**: Added strict `MaintenanceLogisticsConfig` (`ConfigDict(extra="forbid")`, strict booleans/finite bounds, temperature & threshold ordering, excluding `repair_time_hours` to preserve `EraRuntimeContract` ownership) on `LogisticsConfig.maintenance` with `maintenance.enabled -> logistics.enabled` enforcement.
- **Real Class IX stockpile & reachability (`stochastic_warfare/logistics/{stockpile,runtime}.py`)**:
  - Added `CLASS_IX_SUPPLY_CLASS`, `has_unit_spares_supplies()`, `get_unit_spares_available()`, atomic catalog-validated `reserve_unit_spares()` (zero partial debit), and capacity-bounded `return_unit_spares()` on `StockpileManager`.
  - Added `ClassIXAvailability` and `class_ix_reachability()` on `LogisticsRuntime` querying live unit inventory and same-side reachable depots across `condition > 0` supply routes.
- **Single-authority maintenance engine (`stochastic_warfare/logistics/maintenance.py`)**:
  - Added `CANONICAL_CLASS_IX_ITEMS`, `class_ix_item_for_equipment()`, `MaintenancePriority`, `maintenance_priority_for()`, `MaintenanceCancelledEvent`, `MaintenanceFailedEvent`, `MaintenanceRegistrationPlan`, and `MaintenanceRestorePlan`.
  - Bound each runtime-owned `MaintenanceRecord` directly to the unit's live `EquipmentItem` (shared by `Unit.equipment`, `WeaponInstance.equipment`, and `SensorInstance.equipment`), making `condition` and `operational` a single authoritative state across all owners.
  - Added atomic `prepare_unit_registration()` / `commit_unit_registration()` / `register_runtime_units()` rejecting duplicate units, duplicate equipment IDs, aggregate proxies, missing owners, and detached weapon/sensor references fail-closed.
  - Rejected manual synthetic `register_equipment()` and literal `start_repair(..., spare_parts_available=...)` calls when `runtime_owned=True`.
  - Implemented live fault diagnosis in `update()` (including externally battle-damaged equipment and zero-RNG reconciliation for `DESTROYED`/`SURRENDERED` units), `start_repair_from_logistics()`, `cancel_repair()`, `reconcile_unit_interruptions()` (returning unused Class IX kits on `ROUTING`; forfeiting kits and escalating to `DEADLINE` on `DESTROYED`/`SURRENDERED`), `complete_repairs()`, `process_automatic_repairs()` (priority queue, concurrency cap, and `parts_wait_deadline_hours` NMCS escalation), and `sync_unit_capabilities()` (halting vehicles cleanly via `max_speed = 0.0` / `speed = 0.0` when all `PROPULSION` items are non-operational while preserving `UnitStatus.ACTIVE` for depot Class IX delivery and restoring nominal `max_speed` upon repair).
  - Implemented v119 `TYPED_ATOMIC` `get_state()`, `stage_state()`, `commit_state()`, and `set_state()` (schema v2) preserving Wave 0 sorted iteration and keyed `(unit_id, equipment_id)` string invariants while cross-validating live `Unit.equipment`, `WeaponInstance`, `SensorInstance`, propulsion `max_speed`, `StockpileManager` Class IX reservations/maxima, repair concurrency, record timestamps (`<= sim_time`), and `AggregationEngine` suspended archives before any mutation.
- **Loader, engine, aggregation, and checkpoint wiring (`stochastic_warfare/simulation/{scenario_loader,engine,runtime_context,context_checkpoint,aggregation_state}.py`)**:
  - `scenario_loader.py`: Validates all 4 canonical Class IX items exist in catalog when `logistics.maintenance.enabled=True`, constructs `MaintenanceEngine(..., runtime_owned=maint_cfg.enabled)`, registers initial live loadouts, and stages/commits dynamic reinforcement registration with full rollback on failure.
  - `engine.py` (strictly inside maintenance hooks L741-771 and L1688-1736): Eliminated disconnected `EventBus` operational flips for bound records and eliminated raw `object.__setattr__(_u, "status", UnitStatus.DISABLED)`; invokes `update()`, `reconcile_unit_interruptions()`, `complete_repairs()`, `process_automatic_repairs()`, and `sync_unit_capabilities()`.
  - `context_checkpoint.py` & `runtime_context.py`: Upgraded `maintenance_engine` from `LEGACY_CLONE` to `TYPED_ATOMIC` inside v119 (without bumping `_CHECKPOINT_VERSION`), validating live bindings on capture and staging/committing with full cross-owner verification on restore.
  - `aggregation_state.py`: Promoted `maintenance_engine` to `COORDINATED_AGGREGATION_OWNER_NAMES` for `runtime_owned=True` engines (preserving fail-closed rejection for populated legacy non-runtime-owned engines), atomically archiving constituent records and nominal `max_speed` baselines into `suspended_archives[agg_id]` on `aggregate()` and reconciling post-attrition conditions/operationality/mobility on `disaggregate()`.
- **Tests**:
  - Updated/expanded `tests/unit/logistics/test_maintenance.py` (38 unit tests covering all 5×8 domain/category Class IX mappings, doctrinal priority ordering, config validation, atomic Class IX escrow/return, single-authority binding, fail-closed guards, cancellation, and Wave 0 keyed-record invariants).
  - Created `tests/integration/logistics/test_maintenance_lifecycle.py` (10 production `SimulationRuntimeFactory`/`SimulationEngine` behavioral suites proving automatic registration, enabled vs disabled controls + exact `ModuleId.LOGISTICS` RNG accounting, organic & depot-reachable Class IX vs severed-route/empty-depot controls, observable movement halting (`RESOURCE_BLOCKED`) & recovery, observable combat weapon firing gate & recovery, electronics spares isolation for sensors, doctrinal priority ordering under concurrency caps, rout return vs destruction forfeiture cancellation, NMCS `parts_wait_deadline_hours` escalation, dynamic reinforcement registration/repair/checkpoint, and `SimulationRecorder` + FastAPI `GET /api/runs/{id}/events` exposure).
  - Created `tests/integration/checkpoint/test_maintenance_continuation.py` (6 production v119 checkpoint & `REM-016` aggregation suites proving `TYPED_ATOMIC` disposition inside v119, fresh & in-place byte-identical continuation mid-repair with Class IX escrow, 16-case atomic split-brain tamper rejection matrix, full `aggregate -> checkpoint -> archive-tamper rejection -> equipment_degradation_fraction attrition -> disaggregate -> continuation` roundtrip, automatic engine-driven aggregation, and fail-closed legacy populated maintenance rejection).

## Determinism, conventions, scenario evaluation, and simplify review

- **`$validate-conventions` (`CLEAN`)**: Zero Python `random`, module-level `np.random`, wall-clock, `print()`, or `uuid` calls in touched production files; one-way dependency DAG preserved; `ruff check` passes cleanly across all 12 touched Python files.
- **`$audit-determinism` (`DETERMINISTIC`)**: All iterations over units, equipment, priority queues, reservations, and archives use canonical sorted keys; disabled maintenance draws zero `ModuleId.LOGISTICS` RNG steps while enabled maintenance draws deterministically from `ModuleId.LOGISTICS`; `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess replay with active breakdowns, repairs, Class IX escrow, and movement produces byte-identical 72,852-byte v119 checkpoints (`SHA-256 7b525d30a70fb43362a3eaecbe7e4b42710cd1b58a3fae09e0586adc46da7b12`).
- **`$evaluate-scenarios`**: Verified shipped/logistics scenarios with default `logistics.maintenance.enabled = False` remain bit-for-bit `UNCHANGED` vs clean baseline:

| Scenario | Seed | Baseline (`8123865` / `d3a4538`) | Phase 126 (REM-039) | Classification |
|---|---:|---|---|---|
| `test_campaign_logistics` | 42 | `157 ticks, 8 cas, 17 eng, 9/9 moved, issues=[]` | `157 ticks, 8 cas, 17 eng, 9/9 moved, issues=[]` | `UNCHANGED` |
| `test_campaign_logistics` | 43 | `153 ticks, 7 cas, 12 eng, 9/9 moved, issues=[]` | `153 ticks, 7 cas, 12 eng, 9/9 moved, issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 42 | `51 ticks, 16 cas, 65 eng, 13/39 moved, issues=[]` | `51 ticks, 16 cas, 65 eng, 13/39 moved, issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 43 | `60 ticks, 16 cas, 64 eng, 13/39 moved, issues=[]` | `60 ticks, 16 cas, 64 eng, 13/39 moved, issues=[]` | `UNCHANGED` |
| `73_easting` | 42 | `OK (360 ticks, 1 cas, 0 eng, 21/71 moved, issues=[])` | `OK (360 ticks, 1 cas, 0 eng, 21/71 moved, issues=[])` | `UNCHANGED` |

- **`$simplify` (`READY AFTER IN-SCOPE FIXES`)**: Self-review identified and fixed:
  1. Preserved `_get_subsystem_shape(rec_or_id: MaintenanceRecord | str)` compatibility for `tests/unit/performance/test_logistics_performance.py` prefix tests.
  2. Reconciled battle-damaged equipment on `DESTROYED`/`SURRENDERED` units in `update()` without consuming RNG or advancing operating hours so post-destruction checkpoints never hit an `OPERATIONAL` vs `condition == 0.0` split-brain mismatch.
  3. Removed dead helpers (`MaintenanceRecord.bind_equipment()`, `MaintenanceRecord.unbind_equipment()`, `MaintenanceEngine.copy_state_for_aggregation_staging()`, `LogisticsRuntime.has_unit_spares_authority()`, and unused `import copy`) and added checkpoint timestamp monotonicity validation (`repair_start_time <= sim_time`, `fault_detected_time_hours <= sim_time`) plus per-unit repair concurrency enforcement in `_cross_validate_runtime_checkpoint()`.

## Verification evidence

All commands executed via `uv run --no-sync` on the finalized tree (based on `8123865`, locked offline environment):

```bash
uv run --no-sync pytest tests/unit/logistics/ tests/integration/logistics/ tests/unit/checkpoint/test_subsystem_state.py tests/unit/core/test_event_feedback.py tests/unit/environment/test_runtime_subsystems.py tests/unit/performance/test_logistics_performance.py tests/integration/checkpoint/test_maintenance_continuation.py tests/integration/checkpoint/test_era_contract.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/runtime/test_factory_era_behavior.py -q --tb=short -o addopts=
# 839 passed in 485.00s (0 failed, 0 skipped, 0 warnings)

uv run --no-sync ruff check stochastic_warfare/logistics/config.py stochastic_warfare/logistics/stockpile.py stochastic_warfare/logistics/runtime.py stochastic_warfare/logistics/maintenance.py stochastic_warfare/simulation/context_checkpoint.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/scenario_loader.py stochastic_warfare/simulation/runtime_context.py stochastic_warfare/simulation/aggregation_state.py tests/unit/logistics/test_maintenance.py tests/integration/logistics/test_maintenance_lifecycle.py tests/integration/checkpoint/test_maintenance_continuation.py
# All checks passed! (exit 0)

uv run --no-sync python scripts/validate_scenario_data.py
# PASSED (51 sensors, 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 units, 0 errors, 0 warnings, 0 historical-claim deficits)

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (587 annotated_definitions, 511 annotation_scopes, 157 behavioral_oracle, 376 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/phase126-docs-site
# exit 0 (built cleanly in strict mode)

git diff --check 8123865
# exit 0
```

### Exclusions and residual limitations

- Full repository disjoint partitions (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, and Monte Carlo historical backtests were not run in this scoped worker slice.
- Shipped scenario YAMLs retain default `logistics.maintenance.enabled = False` for backward compatibility; scenarios opt into automatic Class IX maintenance via `logistics.maintenance.enabled: true`.
- Theater-level multi-echelon depot repair queues, stochastic diagnostic/repair durations, and cross-unit cannibalization remain out of scope (documented in `docs/specs/maintenance-lifecycle.md`).

## Postmortem

**Verdict:** Complete. Every `REM-039` acceptance criterion and completion stage (`D/L/W/E/X/O/P = Yes`) is proven through production-path behavioral, checkpoint, aggregation, and FastAPI event-exposure evidence on `8123865`.

| Dimension | Verdict |
|---|---|
| Scope | On target; closed all Phase 126 / `REM-039` automatic loadout registration, single condition/readiness authority, real Class IX spares reservation/delivery/consumption/cancellation/escalation, `REM-016` aggregation coordination, and v119 `TYPED_ATOMIC` checkpoint requirements within strict file ownership |
| Quality | High; Tier 1 doctrinal citations (`MIL-HDBK-217F`, `MIL-HDBK-472`, `MIL-STD-810G`, `FM 4-30.31`, `ATP 4-33`, `AR 750-1`, `DA PAM 750-8`, `AR 700-138`), zero fabricated spares, single live `EquipmentItem` authority, fail-closed guards, atomic rollback, zero convention/ruff/link/data deficits |
| Integration | Proven end-to-end across `ScenarioLoader`, `RuntimeLoadoutBuilder`, `StockpileManager`, `LogisticsRuntime`, `MaintenanceEngine`, `SimulationEngine`, `BattleManager`, `CampaignManager`, `MovementDiagnostics`, `AggregationEngine`, `SimulationContext`, `SimulationRecorder`, and FastAPI `/api/runs/{id}/events` |
| New deficits | None introduced; existing Phase 114 / Wave 0 / `REM-016` / `REM-020` / `REM-021` contracts and tests remain 100% intact |
| Validation | 839 pytest tests (0 failed, 0 skipped), `ruff check` (12 files), `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `evaluate_scenarios.py` (5/5 UNCHANGED), `PYTHONHASHSEED=1` vs `999` exact replay (`72,852` bytes), and `git diff --check 8123865` all passed |
| Action items | Coordinator to land shared-registry updates (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`, and `docs/specs/checkpoint-state.md:331` moving `maintenance_engine` from empty-only to coordinated/TYPED_ATOMIC) after `@verifier-w1` verification |

### Completion evidence matrix

| Stage | Status | Evidence locator |
|---|---|---|
| Declared | Yes | Strict `MaintenanceLogisticsConfig` & `LogisticsConfig.maintenance` (`stochastic_warfare/logistics/config.py`), `CANONICAL_CLASS_IX_ITEMS` / `class_ix_item_for_equipment()` / `MaintenancePriority` / `MaintenanceCancelledEvent` / `MaintenanceFailedEvent` / `MaintenanceRegistrationPlan` / `MaintenanceRestorePlan` (`stochastic_warfare/logistics/maintenance.py`), `StockpileManager` Class IX escrow methods (`stockpile.py`), and `ClassIXAvailability` (`runtime.py`); verified in `tests/unit/logistics/test_maintenance.py`. |
| Loaded | Yes | `ScenarioLoader._validate_logistics_catalog()` verifies all 4 canonical Class IX items in `data/logistics/supply_items/class_ix.yaml`, `_create_engines()` merges validated overrides onto `EraRuntimeContract.maintenance_config()` without overriding `repair_time_hours`, registers initial live `Unit.equipment`/`WeaponInstance`/`SensorInstance` loadouts atomically, and `register_dynamic_units()` stages/commits dynamic reinforcements with rollback (`scenario_loader.py`); verified in `test_automatic_registration_and_enabled_vs_disabled_controls`, `test_dynamic_reinforcement_auto_registers_and_repairs_from_class_ix`, and `validate_scenario_data.py`. |
| Wired | Yes | `MaintenanceRecord` delegates directly to live `EquipmentItem` shared with `Unit.equipment`, `WeaponInstance`, and `SensorInstance`; `engine.py` eliminates disconnected `EventBus` operational flips and raw `object.__setattr__(_u, "status", UnitStatus.DISABLED)` and routes `update()`, `reconcile_unit_interruptions()`, `complete_repairs()`, `process_automatic_repairs()`, and `sync_unit_capabilities()` through real `StockpileManager` / `LogisticsRuntime` Class IX reachability; `aggregation_state.py` coordinates `REM-016` archives and post-attrition reconciliation; `context_checkpoint.py` & `runtime_context.py` wire v119 `TYPED_ATOMIC` capture/restore. |
| Enabled | Yes | `test_automatic_registration_and_enabled_vs_disabled_controls` proves enabled vs disabled controls (disabled draws zero `ModuleId.LOGISTICS` RNG and preserves all equipment; enabled draws deterministically and drives breakdowns/repairs); `evaluate_scenarios.py` proves existing scenarios with default `enabled=False` are unchanged. |
| Exercised | Yes | Production `SimulationRuntimeFactory`/`SimulationEngine` runs exercise automatic registration, organic & depot Class IX reservation/delivery, severed-route and empty-depot controls, electronics-vs-ground spares isolation, doctrinal priority ordering under concurrency caps, rout/destruction cancellation, NMCS `parts_wait_deadline_hours` escalation, dynamic reinforcements, `REM-016` aggregation/attrition/disaggregation, and FastAPI event retrieval (`tests/integration/logistics/test_maintenance_lifecycle.py`, `tests/integration/checkpoint/test_maintenance_continuation.py`). |
| Outcome-affecting | Yes | Deadlined propulsion halts vehicles cleanly (`max_speed == 0.0`, `MovementReason.RESOURCE_BLOCKED`, retaining `UnitStatus.ACTIVE` for depot delivery) until real Class IX repairs restore movement (`test_parts_available_vs_unavailable_drives_class_ix_and_mobility_capability`, `test_depot_class_ix_resupply_vs_severed_route_and_empty_depot`); deadlined weapons produce zero engagements until real `spare_parts_ground` completes repair and firing resumes, while deadlined sensors require `spare_parts_electronics` (`test_weapon_and_sensor_capability_gates_and_electronics_spares_isolation`). |
| Persisted/exposed | Yes | `maintenance_engine` upgraded from `LEGACY_CLONE` to `TYPED_ATOMIC` inside v119 (`_CHECKPOINT_VERSION == 119`, `schema_version == 2`); fresh and in-place byte-identical continuations, 16-case atomic split-brain tamper rejection matrix, `REM-016` suspended-archive validation, and `PYTHONHASHSEED=1` vs `999` exact replay (`72,852` bytes) verified in `test_maintenance_continuation.py`; `SimulationRecorder` and FastAPI `GET /api/runs/{id}/events` (`EventItem`) verified in `test_recorder_and_fastapi_events_endpoint_expose_maintenance_events`. |
