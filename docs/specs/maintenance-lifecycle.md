# Automatic Maintenance and Class IX Spares Lifecycle Contract

## Status

Living specification for Phase 126 (`REM-039`), building on:

- `REM-008` / `REM-009` (typed scenario logistics topology and fixed-cadence resupply)
- `REM-016` (concrete subclass, loadout, and supply aggregation round-trip)
- `REM-020` (typed per-interval activity logistics demand)
- `REM-021` (unified Class III/V stockpile authority and live fuel/magazine sync)
- Phase 114 (`EraRuntimeContract` ownership of `repair_time_hours` and once-per-interval maintenance execution)
- Wave 0 (`5af1c31`, `4f47565`: sorted maintenance iteration and keyed `(unit_id, equipment_id)` checkpoint validation)

## Purpose and Scope

This contract defines automatic runtime-owned equipment maintenance and Class IX spare-parts lifecycle integrity across the production path:

`CampaignScenarioConfig.logistics.maintenance -> ScenarioLoader / RuntimeLoadoutBuilder -> MaintenanceEngine (single condition/readiness authority) <-> StockpileManager / LogisticsRuntime (Class IX inventory & depot reachability) -> SimulationEngine -> BattleMovementExecutor / BattleEngagementExecutor / DetectionEngine -> AggregationEngine -> SimulationRecorder / API -> v119 TYPED_ATOMIC checkpoint`

It replaces manual synthetic equipment registration, literal `spare_parts_available` repair calls, disconnected `EventBus` `equip.operational` flips, raw `object.__setattr__(unit, "status", UnitStatus.DISABLED)` mutations, and `LEGACY_CLONE` maintenance checkpointing.

## Authoritative Military and Reliability Basis

| Modeling Decision | Contract Rule | Authoritative Source | Tier & Evidence Type | Applicability and Limits |
|---|---|---|---|---|
| Base reliability & hazard | Exponential constant failure rate `P(fail in dt) = 1 - exp(-dt / MTBF)` with mid-range `base_mtbf_hours = 500.0`, or optional Weibull hazard `h(t) = (k/eta)(t/eta)^(k-1)` (`k = 1.0` identical to exponential; wear-out `k = 1.2-1.8`) | **MIL-HDBK-217F**, *Reliability Prediction of Electronic Equipment* (U.S. DoD, 2 Dec 1991; Notice 2, 28 Feb 1995), Section 5 & Annex B ([everyspec.com/MIL-HDBK/MIL-HDBK-0200-0299/MIL-HDBK-217F_2531/](https://everyspec.com/MIL-HDBK/MIL-HDBK-0200-0299/MIL-HDBK-217F_2531/)) | Tier 1 (Government reliability handbook) | Governs mean-time-between-failure baselines for military electronic/platform systems; subsystem-level failure physics are abstracted to equipment-level hazard rates. |
| Active repair time | `repair_time_hours = 4.0` default, owned authoritatively by `EraRuntimeContract` (cannot be silently contradicted by scenario maintenance overrides) | **MIL-HDBK-472**, *Maintainability Prediction* (U.S. DoD, 24 May 1966 / Notice 1, 12 Jan 1984), Procedure II & V ([everyspec.com/MIL-HDBK/MIL-HDBK-0400-0499/MIL-HDBK-472_5145/](https://everyspec.com/MIL-HDBK/MIL-HDBK-0400-0499/MIL-HDBK-472_5145/)) | Tier 1 (Government maintainability handbook) | Deterministic active repair elapsed time; stochastic diagnostic variance is out of scope. |
| Environmental stress | Ambient temperature `>= 45.0 C` (heat) or `<= -20.0 C` (cold) divides effective MTBF by `1.5` (`environmental_stress_multiplier = 1.5`) | **MIL-STD-810G**, *Environmental Engineering Considerations and Laboratory Tests* (U.S. DoD, 31 Oct 2008), Methods 501.5 (High Temperature) & 502.5 (Low Temperature) | Tier 1 (Military environmental test standard) | Captures high/low ambient temperature reliability degradation; dust/sand/humidity factors remain unmodeled. |
| Deferred maintenance | Operating beyond `maintenance_due_fraction * mtbf` (`0.9 * mtbf`) transitions to `MAINTENANCE_DUE` and halves effective MTBF (`deferred_maintenance_multiplier = 2.0`) | **FM 4-30.31**, *Recovery and Battle Damage Assessment and Repair* (HQDA, Sep 2006) & **ATP 4-33**, *Maintenance Operations* (HQDA, Jul 2019; [armypubs.army.mil](https://armypubs.army.mil/)) | Tier 1 (Official U.S. Army doctrine) | Models increased failure hazard from deferred PMCS while keeping the item mission-capable until breakdown or scheduled shop entry. |
| Class IX spares mapping by category and domain | Electronics/C4I/sensor/navigation/power categories (`SENSOR`, `COMMUNICATION`, `NAVIGATION`, `POWER`) across all domains require `spare_parts_electronics` (`10 kg/kit`). Platform mechanical/weapon/hull categories (`WEAPON`, `PROPULSION`, `PROTECTION`, `UTILITY`) map by unit `Domain`: `GROUND`/`AMPHIBIOUS` -> `spare_parts_ground` (`50 kg/kit`), `AERIAL` -> `spare_parts_aviation` (`30 kg/kit`), `NAVAL`/`SUBMARINE` -> `spare_parts_naval` (`75 kg/kit`). | **ATP 4-33**, *Maintenance Operations* & **AR 750-1**, *Army Materiel Maintenance Policy* (HQDA; [armypubs.army.mil](https://armypubs.army.mil/)), aligned to `data/logistics/supply_items/class_ix.yaml` | Tier 1 (Official doctrine + repository supply catalog) | Covers all 184 units (631 equipment entries) across all 5 `Domain` values with zero uncataloged items or invented unit conversions. |
| Fault states, deadlining, and NMCS escalation | `OPERATIONAL` / `MAINTENANCE_DUE` = Mission Capable (`operational=True`, `condition > deadline_condition_threshold`). `AWAITING_PARTS` = Non-Mission Capable Supply (NMCS, `operational=False`). `UNDER_REPAIR` = Non-Mission Capable Maintenance (NMCM, `operational=False`, Class IX kits escrowed). `DEADLINE` = Non-Mission Capable escalated beyond `parts_wait_deadline_hours` (`24.0 h` default) or interrupted by unit loss (`operational=False`). | **DA PAM 750-8**, *The Army Maintenance Management System (TAMMS) Users Manual* (Status Symbol X / NMCi), **AR 700-138**, *Army Logistics Readiness and Sustainability* (FMC / NMCM / NMCS reporting), & **ATP 4-33** (commander NMC evacuation/deadline time thresholds; [armypubs.army.mil](https://armypubs.army.mil/)) | Tier 1 (Official Army regulations & doctrine) | Mobility deadlining (all `PROPULSION` items non-operational) immobilizes the platform via `max_speed = 0.0` / `speed = 0.0` without falsifying `UnitStatus.DISABLED`, preserving depot Class IX reachability and recovery after repair. |
| Repair priority and concurrency | Deterministic priority tiers: (1) NMC `PROPULSION`/`WEAPON`/`POWER` (shoot/move BDAR triage), (2) NMC `SENSOR`/`COMMUNICATION`/`NAVIGATION`, (3) NMC `PROTECTION`/`UTILITY`, (4) scheduled `MAINTENANCE_DUE` PMCS. Ties break by `(priority, fault_detected_time_hours, unit_id, equipment_id)`. Unit repair concurrency defaults to `max_concurrent_repairs_per_unit = 1`. | **AR 750-1** (NMC high-priority UND 02/05 ahead of routine UND C; oldest highest-priority job first) & **FM 4-30.31** (BDAR fix-forward firepower/mobility prioritization) | Tier 1 (Official Army regulation & doctrine) | Abstracts organic FSC/unit maintainer bay capacity to a per-unit concurrency cap; theater-level depot repair queues remain out of scope. |

## Typed Configuration Contract

`LogisticsConfig` (`stochastic_warfare/logistics/config.py`) gains a strict opt-in `maintenance: MaintenanceLogisticsConfig` block (`ConfigDict(extra="forbid")`):

- `enabled: bool = False` — omission and `enabled: false` are equivalent. `maintenance.enabled = True` requires `logistics.enabled = True`; contradictions fail validation.
- `auto_repair: bool = True` — enables automatic diagnosis, priority queuing, Class IX reservation/start, completion, cancellation, and parts-shortage escalation.
- Optional validated tuning overrides: `base_mtbf_hours` (`> 0`, default `500.0`), `deferred_maintenance_multiplier` (`>= 1`, default `2.0`), `spare_parts_per_repair` (`> 0`, default `1.0`), `environmental_stress_multiplier` (`>= 1`, default `1.5`), `environmental_stress_threshold_c` (default `45.0`), `cold_stress_threshold_c` (default `-20.0`, `< environmental_stress_threshold_c`), `maintenance_due_fraction` (`(0, 1]`, default `0.9`), `condition_restored_after_repair` (`(0, 1]`, default `0.95`, `> deadline_condition_threshold`), `deadline_condition_threshold` (`[0, 1)`, default `0.0`), `parts_wait_deadline_hours` (`> 0`, default `24.0`), `max_concurrent_repairs_per_unit` (`int >= 1`, default `1`), `use_weibull` (default `False`), `weibull_shape_k` (`> 0`, default `1.0`).
- `repair_time_hours` remains exclusively owned by `EraRuntimeContract`.

## Automatic Registration and Single Condition/Readiness Authority

When `logistics.maintenance.enabled = True`, `MaintenanceEngine` runs in `runtime_owned=True` mode:

1. **Initial forces**: `ScenarioLoader._create_engines()` registers every live initial unit (`Unit.equipment`, `unit_weapons`, `unit_sensors`) via `MaintenanceEngine.register_runtime_units()`.
2. **Dynamic reinforcements**: `register_dynamic_units()` stages `MaintenanceEngine.prepare_unit_registration()` and commits `commit_unit_registration()` atomically alongside loadout, morale, targeting, and logistics registration, with full rollback on failure.
3. **REM-016 aggregation/disaggregation**: `aggregation_state.py` classifies `maintenance_engine` as a coordinated owner (`COORDINATED_AGGREGATION_OWNER_NAMES`). Aggregating moves constituent records and nominal `max_speed` baselines into `suspended_archives[agg_id]` (forbidding proxy equipment records). Disaggregating restores archived constituent records, reconciles post-attrition equipment conditions/operational flags, rebinds live `EquipmentItem` references, and re-synchronizes propulsion mobility atomically.
4. **Fail-closed rejections**: Duplicate unit IDs, duplicate equipment IDs, aggregate proxy units, missing-owner records, detached weapon/sensor equipment references, manual synthetic `register_equipment()` calls, and literal `start_repair(..., spare_parts_available=...)` calls all raise `ValueError`.
5. **Single live authority**: Each runtime-bound `MaintenanceRecord` holds a direct reference to the unit's live `EquipmentItem` (the exact object also referenced by `WeaponInstance.equipment` and `SensorInstance.equipment`). Reading or mutating `MaintenanceRecord.condition` or `MaintenanceRecord.operational` reads and mutates that single live `EquipmentItem`. Disconnected `EventBus` operational flips and raw `object.__setattr__(unit, "status", UnitStatus.DISABLED)` mutations in `SimulationEngine` are eliminated.

## Class IX Spares Reservation, Consumption, Cancellation, and Failure

- **Reservation (escrow)**: `MaintenanceEngine.start_repair_from_logistics()` verifies real Class IX on-hand inventory in `StockpileManager` via `StockpileManager.reserve_unit_spares(unit_id, item_id, qty, timestamp=...)` (catalog-validated `CLASS_IX`, no partial reservation). Debiting on reservation prevents double-spending across concurrent faults and immediately exposes the Class IX deficit to `LogisticsRuntime._resupply()`.
- **Logistics reachability**: When on-hand unit Class IX is insufficient, `MaintenanceEngine` queries `LogisticsRuntime.class_ix_reachability()` to inspect same-side reachable depots (requiring `enable_supply_network=True`, route `condition > 0`, and positive depot stock). Repairs start only once real Class IX kits are delivered to the unit's `StockpileManager` inventory (bounded by kit weight, depot throughput, and route capacity); otherwise `MaintenanceFailedEvent` is published once per shortage episode (`"awaiting_depot_resupply"`, `"insufficient_class_ix_spares"`, or `"no_reachable_class_ix_supply"`).
- **Completion**: Reaching `estimated_repair_hours` permanently accounts `consumed_spares_qty += reserved_spares_qty`, clears the reservation, restores `EquipmentItem.condition = condition_restored_after_repair` and `EquipmentItem.operational = True`, restores propulsion `unit.max_speed` if propulsion was deadlined, and publishes `MaintenanceCompletedEvent`.
- **Cancellation**: If a unit transitions to `DESTROYED`, `SURRENDERED`, or `ROUTING` while a repair is `UNDER_REPAIR` (or on explicit `cancel_repair()`), the repair cancels and publishes `MaintenanceCancelledEvent`: intact/routing cancellations return unused escrowed Class IX kits to `StockpileManager` bounded by `maximum_inventory` (recording `spares_returned` and `spares_forfeited`), while destroyed/surrendered cancellations forfeit the escrowed kits and transition to `DEADLINE`.
- **Parts-wait deadline escalation**: An `AWAITING_PARTS` fault whose unrelieved wait reaches `parts_wait_deadline_hours` escalates to `DEADLINE` and publishes `MaintenanceFailedEvent(reason="parts_wait_deadline_exceeded")`. If Class IX parts later become available and `auto_repair=True`, the deadlined item can re-enter repair automatically.

## State and v119 `TYPED_ATOMIC` Checkpoint Contract

- `_CHECKPOINT_VERSION` remains `119`.
- `maintenance_engine` moves from `LEGACY_CLONE` to `TYPED_ATOMIC` in `stochastic_warfare/simulation/context_checkpoint.py`.
- `MaintenanceEngine` implements `get_state()`, `stage_state(...) -> MaintenanceRestorePlan`, `commit_state(plan, live_units=...)`, and `set_state(...)`.
- Serialized envelope (`schema_version: 2`) contains exact keys: `schema_version`, `runtime_owned`, `sim_time`, `subsystem_shapes`, `unit_base_max_speeds`, `records`, `suspended_archives`.
- On both capture (`SimulationContext._capture_checkpoint_snapshot()`) and restore (`SimulationContext._apply_state()`), `stage_state()` validates before any mutation:
  - exact key topology, strict scalar/enum types, finite bounds, and Wave 0 keyed `(unit_id, equipment_id)` string matches;
  - status-to-operational and status-to-reservation invariants;
  - for `runtime_owned=True`: exact equality of active concrete unit IDs and per-unit equipment IDs against staged `units_by_side` (forbidding proxy, missing, extra, or duplicate records); exact `(category, domain, required_spares_item_id, condition, operational)` match against staged `Unit.equipment`, `unit_weapon_states`, and `unit_sensor_states`; mobility `max_speed` consistency against propulsion operational status; active Class IX reservation validity against `StockpileManager` maxima and catalog items; and exact `suspended_archives` agreement with `AggregationEngine` archived constituent equipment snapshots.
- Any mismatch raises `ValueError` atomically before any context, roster, weapon, sensor, logistics, or maintenance state mutates.
- Legacy versionless/standalone payloads are admitted only when `runtime_owned=False` and `allow_legacy_state=True`.

## Non-Goals

- Does not change `_CHECKPOINT_VERSION` (`119`) or alter `EraRuntimeContract` ownership of `repair_time_hours`.
- Does not modify `api/*`, `frontend/*`, `battle.py`, `campaign.py`, or unit/sensor YAML catalogs.
- Does not introduce multi-echelon repair depot queues, stochastic repair durations, or cannibalization between units.

## Verification Plan

1. **Initial failing behavioral proof**: Run production `SimulationRuntimeFactory` / `SimulationEngine` tests asserting automatic registration, Class IX reservation/consumption, weapon/mobility capability loss & restoration, and atomic split-brain rejection before implementation.
2. **Unit tests (`tests/unit/logistics/test_maintenance.py`)**: Class IX domain/category mapping across all 5 domains and 8 categories, priority ordering, Weibull/exponential breakdown, single-authority binding, reservation/cancellation/failure lifecycle, Wave 0 keyed-record invariants, and `TYPED_ATOMIC` staging/rollback.
3. **Production integration tests (`tests/integration/logistics/test_maintenance_lifecycle.py`)**: Enabled vs disabled controls; organic & depot-reachable parts-available vs parts-unavailable controls; real Class IX inventory consumption & depot delivery; observable combat (broken weapon cannot fire until repaired, then fires) and movement (broken propulsion halts vehicle with `RESOURCE_BLOCKED`, then resumes after repair); priority ordering; cancellation on unit rout/destruction; parts-wait deadline escalation; dynamic reinforcements; recorder & FastAPI event exposure; exact `ModuleId.LOGISTICS` RNG accounting.
4. **Checkpoint & aggregation tests (`tests/integration/checkpoint/test_maintenance_continuation.py`)**: Fresh and in-place v119 byte-identical continuation across breakdown, active repair with reserved Class IX, completion, cancellation, and REM-016 aggregation/disaggregation with attrition; atomic rollback across all split-brain tamper classes (equipment/weapon/sensor condition/operational mismatch, forged/missing reservation, proxy record, missing/extra record, mobility mismatch, archived constituent mismatch); `PYTHONHASHSEED` replay invariance.
5. **Regression & boundary gates**: `ruff check`, `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `evaluate_scenarios.py`, and `git diff --check`.
