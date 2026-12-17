# REM-021 - Class III/V Authority and Live Entity Fuel/Ammo Sync

**Status:** Complete (pending coordinator backlog/index landing)

**Base revision:** `d3a4538` (post-Wave 1/2 `main`, including both prerequisites REM-016 aggregation and REM-020 typed activity logistics demand)

## Why this remediation exists

Before REM-021, abstract logistics stockpiles and live entity fuel/ammunition stores operated with split authority:

- `StockpileManager` tracked Class III/IIIA fuel and Class V ammunition for `get_supply_state()`, `SupplyDeliveredEvent`/`SupplyShortageEvent`/`SupplyDepletedEvent`, and `supply_exhausted` victory, while `BattleMovementExecutor` gated and burned live `Unit.fuel_remaining`, `BattleEngagementExecutor` and `TimeOnTarget` gated and consumed live `WeaponInstance.ammo_state`, and `RunManager._capture_frame()` projected `fp`/`ap` solely from live entity fields (with an `ap` denominator `remaining + fired` that could never reflect reloads accurately).
- `data/logistics/supply_items/` had no `class_v.yaml`; physical munition definitions lived solely in `data/ammunition/` (+ `data/eras/*/ammunition/`), so scenarios could not even declare catalog-backed Class V items on unit profiles or depots.
- Depot deliveries replenished `StockpileManager` without refilling `Unit.fuel_remaining` or `WeaponInstance.ammo_state`, so an exhausted unit could look resupplied in logistics while remaining permanently halted or unable to fire (and `enable_ammo_gate` permanently blocked reloaded magazines via cumulative `_ammo_expended`).
- Tactical movement fuel burn and live weapon firing debited live entity stores without debiting `StockpileManager`, creating split-brain contradictions across `supply_exhausted` victory, `get_supply_state()`, movement/ammo gates, and API frame `fp`/`ap`.
- REM-016 disaggregation multiplied net proxy deliveries across all `N` constituents (`N * delta` fabrication), failed to preserve whole-integer Class V on odd constituent sums, and could diverge live fuel/magazines from restored `StockpileManager` inventories.
- v119 checkpoints did not cross-validate live `fuel_remaining`, live `unit_weapon_states`, or archived aggregate constituent snapshots against `StockpileManager` Class III/IIIA and Class V balances.

REM-021 establishes one explicit conservative authority and bidirectional synchronization contract binding `StockpileManager` Class III/IIIA and Class V with live entity fuel tanks, live weapon magazines, tactical/TOT firing, movement fuel burn, victory evaluation, API frame projections, REM-016 aggregation/disaggregation, and v119 atomic checkpoints.

## Authoritative contract

Requirements from [`docs/remediation-backlog.md`](../remediation-backlog.md#rem-021-abstract-supplies-and-live-fuelammunition-have-split-authority):

1. **Single catalog-backed authority without invented conversions**:
   - Physical fuel densities come directly from `data/logistics/supply_items/class_iii.yaml` (`fuel_diesel = 0.85 kg/L`, `fuel_jp8 = 0.80 kg/L`, `fuel_bunker = 0.96 kg/L`, `fuel_avgas = 0.72 kg/L`). When a unit defines a positive physical `fuel_capacity` in metric tons (e.g. `NavalUnit` `ddg51` at `600.0 t`), total `maximum_inventory` Class III/IIIA mass is strictly validated against `fuel_capacity`.
   - Every physical (non-`DIRECTED_ENERGY`, `mass_kg > 0`) `AmmoDefinition` in `data/ammunition/` (and active era overrides) is registered into `SupplyItemLoader` as a `CLASS_V` supply item with `weight_per_unit_kg = ammo_def.mass_kg` and `volume_per_unit_m3 = 0.0` (failing closed on any ID collision). `DIRECTED_ENERGY` charges (`mass_kg == 0.0`) are excluded from Class V and rejected if declared.
   - `CLASS_V` quantities must be whole non-negative integers in config (`SupplyQuantityConfig`), depots, unit inventories, and deliveries; `CLASS_V` is rejected in time-based `*_consumption_per_hour` activity rates.
   - When a unit profile declares `CLASS_V` in `maximum_inventory`, each declared `ammo_id` must be compatible with at least one physical weapon on the unit and satisfy `1 <= max_qty <= sum(weapon.definition.magazine_capacity)` across compatible weapons. Those declared entries define the unit's complete physical ammunition inventory (undeclared physical ammo types initialize to `0` while retaining exact `rounds_by_type` keys for checkpoint integrity; `DIRECTED_ENERGY` charges are untouched). Profiles omitting `CLASS_V` (including `test_campaign_logistics` and REM-020 tests) keep default weapon magazines untouched.
2. **Conservative bidirectional synchronization**:
   - **Initialization & dynamic reinforcements**: `LogisticsRuntime.initialize()` and `commit_unit_registration()` validate physical fuel/magazine bounds, synchronize live `unit.fuel_remaining` to `StockpileManager.get_unit_fuel_fraction()`, and allocate exact Class V whole rounds into compatible `WeaponInstance.ammo_state` bounded by `magazine_capacity` (with full rollback of live fuel/speed/magazines on any failure). `ScenarioLoader.load()` initializes `LogisticsRuntime` *before* `TimeOnTargetMissionResolver.resolve()` so scheduled TOT missions see authoritative Class V magazines.
   - **Tactical movement fuel burn**: When `enable_fuel_consumption` and Class III/IIIA authority are active, `BattleMovementExecutor` debits exact liters via `LogisticsRuntime.consume_movement_fuel()` and syncs `unit.fuel_remaining` (halting at `0.0` with `MovementReason.RESOURCE_BLOCKED`).
   - **Weapon firing (battle + TOT)**: `BattleEngagementExecutor` (all routed, indirect, and direct-fire paths) and `SimulationEngine` (immediately after `IndirectFireEngine.update_time_on_target()`) debit exact fired rounds from `StockpileManager` Class V via `LogisticsRuntime.consume_weapon_ammunition()` / `sync_planned_weapon_ammunition()` and verify post-fire equality against live magazines.
   - **Depot delivery & cadence burn**: `StockpileManager.deliver_to_unit()` computes whole-integer Class V transfers via exact `fractions.Fraction` floor against `max_quantity_tons * 1000 / mass_kg` (zero fractional shells created or lost; `capture_depot()` likewise floors Class V). `LogisticsRuntime._resupply()` immediately syncs delivered fuel into `unit.fuel_remaining` and loads exact delivered whole rounds into live magazines via `WeaponInstance.reload_bounded()`; `_consume_interval()` syncs post-burn fuel into `unit.fuel_remaining`, with full live fuel/speed/magazine rollback on any exception.
   - **No split-brain gates or projections**: Under Class V authority, `enable_ammo_gate` in `BattleManager` (`_targeting_ammunition`, `_intent_ammunition`) and `BattleEngagementExecutor` never permanently blocks a resupplied live magazine (`available(ammo_id) > 0`). `VictoryEvaluator._check_supply_exhausted()`, `StockpileManager.get_supply_state()`, movement fuel gates, weapon ammo gates, and `RunManager._capture_frame()` `fp`/`ap` all read synchronized Class III/IIIA and Class V state (and non-logistics `ap` uses `magazine_capacity` so reloaded magazines never exceed `1.0` or distort denominators).
3. **REM-016 aggregation/disaggregation conservation**:
   - Aggregating constituents floors average Class V on the proxy (`floor(avg) <= max`), eliminating fractional proxy shells on odd constituent totals (`1 + 2 = 3`) while guaranteeing mathematically that any proxy delivery fits within constituent physical headroom.
   - Disaggregating distributes net depot deliveries (`live_qty > base_qty`) conservatively via `_distribute_conservative_delivery()` across constituents rather than multiplying by `N`, guaranteeing `depot_before + sum(units_before) == depot_after + sum(units_after)` with zero fabrication or loss, and synchronizes restored live `fuel_remaining` and live weapon magazines to restored `StockpileManager` Class III/V.
   - `AggregationEngine.apply_aggregate_losses()` floors proxy Class V by `1 - max(supply_loss_fraction, ammo_expenditure_fraction)` and disaggregation reconciles attrition without double-counting.
4. **v119 atomic checkpoint integrity (no version bump)**:
   - `_CHECKPOINT_VERSION` stays `119` and `logistics_runtime.schema_version` stays `2`.
   - `GroundUnit`, `AerialUnit`, and `NavalUnit` atomically validate finite `[0.0, 1.0]` `fuel_remaining` (and finite `>= 0.0` `fuel_capacity` on `NavalUnit`) in `set_state()` prior to mutating live state.
   - `LogisticsRuntime.stage_state()` (fed `expected_weapon_states` from `SimulationContext.set_state()` and `aggregation_state.py`) and `stage_supply_inventory()` (for archived aggregate constituent snapshots) cross-validate live `fuel_remaining`, live `unit_weapon_states`, undeclared physical ammo `== 0`, physical fuel/magazine capacities, and whole-integer Class V balances across concrete units, proxies, depots, and archived constituents, failing closed atomically before any mutation.

## Initial red evidence (clean `d3a4538`)

Before editing production files, running the initial 4-test production behavioral oracle on clean `d3a4538` failed 4/4 as expected:

```bash
uv run --no-sync pytest tests/integration/logistics/test_fuel_ammo_authority.py -q --tb=short -o addopts=
# 4 failed in 9.03s on clean d3a4538:
# - test_initial_class_iii_and_class_v_sync_live_fuel_magazines_and_api_frame:
#     ScenarioReferenceError: unknown supply item 'm829a3_apfsds'
# - test_fuel_exhaustion_blocks_movement_and_depot_delivery_restores_mobility:
#     AssertionError: assert 1.0 == 0.01 (GroundUnit.fuel_remaining ignored Class III)
# - test_firing_debits_class_v_triggers_victory_and_depot_resupply_restores_firing:
#     ScenarioReferenceError: unknown supply item 'm829a3_apfsds'
# - test_split_brain_fuel_checkpoint_rejected_atomically:
#     Failed: DID NOT RAISE ValueError (split-brain checkpoint silently loaded)
```

## Implementation summary

- **Catalog & stockpile authority (`stochastic_warfare/logistics/{stockpile,config}.py`, `stochastic_warfare/combat/ammunition.py`)**:
  - `register_ammunition_catalog_items()` registers physical `AmmoDefinition`s as `CLASS_V` items with exact `mass_kg`; `SupplyQuantityConfig` rejects fractional `CLASS_V`.
  - `StockpileManager` adds `FUEL_SUPPLY_CLASSES`, `has_unit_fuel_supplies()`, `get_unit_fuel_totals()`, `get_unit_fuel_fraction()`, `consume_unit_fuel_fraction()`, `has_unit_ammo_supplies()`, `get_unit_ammo_totals()`, `get_unit_ammo_fraction()`, exact `Fraction`-floored whole-round Class V `deliver_to_unit()`, and integer-floored Class V `capture_depot()`.
  - `WeaponInstance` adds `magazine_free_capacity()` and `reload_bounded()`.
- **Unit validation (`stochastic_warfare/entities/unit_classes/{ground,aerial,naval}.py`)**:
  - Strict atomic validation of finite `[0.0, 1.0]` `fuel_remaining` (and finite `>= 0.0` `fuel_capacity` on `NavalUnit`) before `super().set_state()`.
- **Runtime sync & battle/TOT/API wiring (`stochastic_warfare/logistics/runtime.py`, `stochastic_warfare/simulation/{scenario_loader,battle_executor_contracts,battle,battle_movement_executor,battle_engagement_executor,engine,runtime_context,context_checkpoint}.py`, `api/run_manager.py`)**:
  - Added typed `BattleTargetingRuntime.logistics_runtime` (inherited by `BattleMovementRuntime` and `BattleEngagementRuntime`) so battle executors access `ctx.logistics_runtime` directly without `getattr`, satisfying `tests/contracts/serialization/test_battle_executor_boundaries.py`.
  - Wired `LogisticsRuntime` fuel/ammo authority methods into `ScenarioLoader` (pre-TOT init + dynamic reinforcements), `BattleMovementExecutor` (movement burn), `BattleEngagementExecutor` & `BattleManager` (firing debit + `enable_ammo_gate` resupply compatibility), `SimulationEngine` (TOT delta sync + `unit_weapons` cadence sync), `SimulationContext.set_state()` (v119 cross-validation), and `RunManager._capture_frame()` (`fp`/`ap` synchronization).
- **Aggregation conservation (`stochastic_warfare/simulation/{aggregation_state,aggregation}.py`)**:
  - Floored proxy Class V initialization/attrition, conservative `_distribute_conservative_delivery()` eliminating `N * delta` fabrication, full post-roster `expected_weapon_states` staging, live constituent fuel/magazine sync on disaggregation, and archived constituent snapshot cross-validation.
- **Tests**:
  - `tests/unit/logistics/test_fuel_ammo_authority.py` (7 unit tests covering catalog registration, collision rejection, fractional Class V config rejection, `reload_bounded`, mass-limited whole-shell delivery & depot capture, single/multi-fuel fraction burn, and atomic unit `fuel_remaining`/`fuel_capacity` validation).
  - `tests/integration/logistics/test_fuel_ammo_authority.py` (8 production `SimulationRuntimeFactory`/`SimulationEngine` behavioral suites covering enabled vs disabled controls, all 5 fail-closed capacity/compatibility/rate/naval checks, movement fuel burn & depot mobility restoration, Class V firing debit -> `supply_exhausted` victory & mass-limited whole-round delivery restoring firing under `enable_ammo_gate=True`, TOT overbooking & firing debit, dynamic reinforcements, REM-016 odd-sum/delivery conservation/attrition roundtrips, and v119 fresh/in-place continuation, zero `ModuleId.LOGISTICS` RNG advance, and 5-class atomic split-brain tamper rejection).
  - `tests/api/test_logistics_frame_authority.py` (real FastAPI `POST /api/runs/from-config` -> `GET /api/runs/{run_id}/frames?scope=PRIVILEGED_ENGINE` proving synchronized `fuel_pct`/`ammo_pct` initial state, firing depletion, and depot resupply).

## Determinism, conventions, scenario evaluation, and simplify review

- **`$validate-conventions` (`CLEAN`)**: Zero Python `random`, module-level `np.random`, wall-clock, or `print()` calls in production diff; one-way dependency DAG preserved; `tests/contracts/serialization/test_battle_executor_boundaries.py` passes (zero `getattr(ctx, ...)` in battle executors); `ruff check` passes cleanly across all 21 touched Python files.
- **`$audit-determinism` (`DETERMINISTIC`)**: All iterations over supply classes, item IDs, unit IDs, and planned attachments use canonical sorted keys; `ModuleId.LOGISTICS` RNG state advances zero steps; `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess runs produce byte-identical 58,484-byte `engine.get_state()` JSON; fresh and in-place v119 mid-run continuations match uninterrupted baselines byte-for-byte.
- **`$evaluate-scenarios`**: Compared clean baseline `d3a4538` vs REM-021 on `test_campaign_logistics` (enabled logistics, no Class V declared) and `suwalki_gap` (disabled logistics control), seeds 42 and 43 — all 39 semantic fields match identically:

| Scenario | Seed | Baseline (`d3a4538`) | Current (REM-021) | Classification |
|---|---:|---|---|---|
| `test_campaign_logistics` | 42 | `draw / time_expired`, 157 ticks, 260,805 s, 8 cas, 17 eng, 9/9 moved, `issues=[]` | `draw / time_expired`, 157 ticks, 260,805 s, 8 cas, 17 eng, 9/9 moved, `issues=[]` | `UNCHANGED` |
| `test_campaign_logistics` | 43 | `draw / time_expired`, 153 ticks, 260,785 s, 7 cas, 12 eng, 9/9 moved, `issues=[]` | `draw / time_expired`, 153 ticks, 260,785 s, 7 cas, 12 eng, 9/9 moved, `issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 42 | `red / force_destroyed`, 51 ticks, 255 s, 16 cas, 65 eng, 13/39 moved, `issues=[]` | `red / force_destroyed`, 51 ticks, 255 s, 16 cas, 65 eng, 13/39 moved, `issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 43 | `red / force_destroyed`, 60 ticks, 300 s, 16 cas, 64 eng, 13/39 moved, `issues=[]` | `red / force_destroyed`, 60 ticks, 300 s, 16 cas, 64 eng, 13/39 moved, `issues=[]` | `UNCHANGED` |

- **`$simplify` (`READY AFTER IN-SCOPE FIXES`)**: Self-review identified and fixed:
  1. Added typed `BattleTargetingRuntime.logistics_runtime` (coordinator-approved) and removed all `getattr(ctx, ...)` calls in battle executors so both `BattleMovementExecutor` and `BattleEngagementExecutor` receive `logistics_runtime` through the strict typed executor contract.
  2. Extracted duplicated TOT pre/post ammunition counting out of `SimulationEngine.step()` into `LogisticsRuntime.snapshot_planned_weapon_ammunition()` and `sync_planned_weapon_ammunition()`, cutting the `engine.py` hunk by 21 lines.
  3. Hardened `StockpileManager.capture_depot()`, proxy Class V aggregation/attrition (`aggregation.py`, `aggregation_state.py`), and `LogisticsRuntime.stage_state()` so proxy units cannot hold fractional Class V rounds and attrition never double-applies `supply_loss_fraction` onto `ammo_expenditure_fraction`.

## Verification evidence

All commands executed with `uv run --no-sync` on the finalized tree (based on `d3a4538`, locked `--all-extras` environment):

```bash
uv run --no-sync pytest tests/unit/logistics/ tests/integration/logistics/ tests/contracts/serialization/test_battle_executor_boundaries.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/checkpoint/test_ammunition_integrity.py tests/integration/checkpoint/test_time_on_target_continuation.py tests/integration/loadout/test_weapon_multiplicity.py tests/unit/simulation/test_aggregation.py tests/api/test_frame_enrichment.py tests/api/test_logistics_frame_authority.py -q --tb=short -o addopts=
# 783 passed, 3 warnings in 407.81s (0 failed, 0 skipped; warnings are numba @njit deprecation warnings)

uv run --no-sync pytest tests/e2e/test_scenario_smoke.py tests/e2e/test_research_spine.py -k test_campaign_logistics -q --tb=short -o addopts=
# 2 passed, 45 deselected in 12.27s

uv run --no-sync ruff check api/run_manager.py stochastic_warfare/combat/ammunition.py stochastic_warfare/entities/unit_classes/aerial.py stochastic_warfare/entities/unit_classes/ground.py stochastic_warfare/entities/unit_classes/naval.py stochastic_warfare/logistics/config.py stochastic_warfare/logistics/runtime.py stochastic_warfare/logistics/stockpile.py stochastic_warfare/simulation/aggregation.py stochastic_warfare/simulation/aggregation_state.py stochastic_warfare/simulation/battle.py stochastic_warfare/simulation/battle_engagement_executor.py stochastic_warfare/simulation/battle_executor_contracts.py stochastic_warfare/simulation/battle_movement_executor.py stochastic_warfare/simulation/context_checkpoint.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/runtime_context.py stochastic_warfare/simulation/scenario_loader.py tests/unit/logistics/test_fuel_ammo_authority.py tests/integration/logistics/test_fuel_ammo_authority.py tests/api/test_logistics_frame_authority.py
# All checks passed! (exit 0)

uv run --no-sync python scripts/validate_scenario_data.py
# PASSED (51 sensors, 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 units, 0 errors, 0 warnings, 0 historical-claim deficits)

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (587 annotated_definitions, 511 annotation_scopes, 157 behavioral_oracle, 376 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/rem021-docs-site
# exit 0 (built in 3.42s)

git diff --check d3a4538
# exit 0
```

### Exclusions and residual limitations

- Full repository disjoint partitions (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, and Monte Carlo historical backtests were not run in this scoped worker slice.
- `IndirectFireEngine._validate_external_resource_transition()` (`stochastic_warfare/combat/indirect_fire.py:1265-1271`, outside REM-021 file ownership) enforces monotonic non-increasing ammunition between TOT milestones because `IndirectFireEngine` checkpoint state does not carry a Class V resupply ledger (and `_CHECKPOINT_VERSION` stays `119`). Scheduled TOT scenarios with Class V logistics initialize pre-TOT, reject overbooked plans, debit Class V on fire, and round-trip v119 checkpoints cleanly; mid-TOT Class V depot resupply to a battery already participating in an active TOT plan remains unsupported until a future TOT resupply-provenance ledger is added.
- Casualty-driven Class VIII and repair-driven Class IX lifecycles remain tracked separately under REM-038 and REM-039.

## Postmortem

**Verdict:** Complete. Every REM-021 acceptance criterion and completion stage (`D/L/W/E/X/O/P = Yes`) is proven through production-path behavioral, checkpoint, aggregation, and HTTP API evidence on `d3a4538`.

| Dimension | Verdict |
|---|---|
| Scope | On target; closed all REM-021 Class III/V authority, live fuel/magazine bidirectional sync, conservation, victory/gate/API parity, REM-016 aggregation conservation, and v119 atomic split-brain rejection requirements within strict file ownership |
| Quality | High; exact catalog densities & munition masses (zero invented conversions), exact `Fraction`-floored whole-integer Class V transfers, strict typed executor boundaries, atomic rollback across all mutation paths, zero RNG draws, clean Ruff and test-evidence audits |
| Integration | Fully proven across `ScenarioLoader`, `SimulationRuntimeFactory`/`SimulationEngine`, `BattleMovementExecutor`, `BattleEngagementExecutor`, `BattleManager`, `TimeOnTarget`, `LogisticsRuntime`, `StockpileManager`, `VictoryEvaluator`, `AggregationEngine`, `RunManager`, and FastAPI `/api/runs/{id}/frames` |
| New deficits | None introduced; documented existing `IndirectFireEngine` mid-TOT resupply-ledger boundary (`indirect_fire.py:1265-1271`, out of scope without schema bump) |
| Validation | 783 logistics/boundary/checkpoint/aggregation/loadout/API tests, 2 E2E logistics smoke/spine tests, `ruff check` (21 files), `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `evaluate_scenarios.py` (4/4 UNCHANGED vs `d3a4538`), `PYTHONHASHSEED` 1 vs 999 replay, and `git diff --check d3a4538` all passed |
| Action items | Coordinator to update shared registries (`docs/remediation-backlog.md`, `docs/devlog/index.md`, and optionally note REM-021 closure at `docs/specs/checkpoint-state.md:611`) on wave landing |

### Completion evidence matrix

| Stage | Status | Evidence locator |
|---|---|---|
| Declared | Yes | `SupplyQuantityConfig` whole-integer `CLASS_V` validation (`stochastic_warfare/logistics/config.py`), `register_ammunition_catalog_items()` & `FUEL_SUPPLY_CLASSES` (`stockpile.py`), `WeaponInstance.reload_bounded()` (`combat/ammunition.py`), atomic unit `fuel_remaining`/`fuel_capacity` bounds (`entities/unit_classes/{ground,aerial,naval}.py`), and `BattleTargetingRuntime.logistics_runtime` (`battle_executor_contracts.py`); verified in `tests/unit/logistics/test_fuel_ammo_authority.py`. |
| Loaded | Yes | `ScenarioLoader._create_loaders()` registers physical `data/ammunition/` items as `CLASS_V` (`weight_per_unit_kg = mass_kg`), `_validate_logistics_catalog()` rejects `CLASS_V` in hourly demand rates and excludes `DIRECTED_ENERGY`, and `LogisticsRuntime` validates physical `NavalUnit.fuel_capacity` & weapon `magazine_capacity`/compatibility before `TimeOnTargetMissionResolver.resolve()` (`scenario_loader.py`, `logistics/runtime.py`); verified in `test_fail_closed_catalog_capacity_and_rate_rejections`, `test_time_on_target_scheduled_fire_enforces_and_debits_class_v`, and `validate_scenario_data.py`. |
| Wired | Yes | Bidirectional sync wired through `BattleMovementExecutor` (`consume_movement_fuel`), `BattleEngagementExecutor` & `BattleManager` (`consume_weapon_ammunition` + `enable_ammo_gate` resupply compatibility), `SimulationEngine` (`snapshot_planned_weapon_ammunition` / `sync_planned_weapon_ammunition` + `unit_weapons` cadence sync), `ScenarioLoader.register_runtime_units()`, `AggregationEngine` / `aggregation_state.py`, `SimulationContext.set_state()`, and `RunManager._capture_frame()`. |
| Enabled | Yes | `test_initial_class_iii_and_class_v_sync_enabled_vs_disabled_control` proves enabled Class III/V initializes live `fuel_remaining`, magazines, `get_supply_state()`, and `fp`/`ap` while disabled logistics leaves full tanks (`1.0`) and default magazines (`42` rounds) untouched; `evaluate_scenarios.py` confirms legacy `test_campaign_logistics` and `suwalki_gap` are unchanged. |
| Exercised | Yes | Production `SimulationRuntimeFactory` / `SimulationEngine` tests exercise tactical movement fuel burn, idle/combat fuel exhaustion, `MovementReason.RESOURCE_BLOCKED`, depot fuel delivery restoring movement, live firing debiting Class V, mass-limited whole-shell delivery (`floor(22 / 8.9) = 2`) restoring firing under `enable_ammo_gate=True`, TOT fire, dynamic reinforcements, REM-016 odd-sum/delivery/attrition aggregation roundtrips, and FastAPI HTTP `/api/runs/{id}/frames`. |
| Outcome-affecting | Yes | Fuel exhaustion halts advance (`RESOURCE_BLOCKED`) and depot delivery restores movement; live weapon firing debits Class V to trigger `supply_exhausted` victory (`test_firing_debits_class_v_triggers_victory_and_mass_limited_resupply_restores_firing`); depot Class V delivery reloads empty magazines and resumes firing under `enable_ammo_gate=True`. |
| Persisted/exposed | Yes | Strict v119 `TYPED_ATOMIC` checkpoints (`_CHECKPOINT_VERSION == 119`, `logistics_runtime.schema_version == 2`) preserve byte-identical fresh and in-place continuations, reject all 5 split-brain tamper classes atomically (`fuel_remaining`, `unit_weapon_states`, undeclared ammo, fractional Class V on unit/depot, archived aggregate constituent snapshots), and expose synchronized `fuel_pct`/`ammo_pct` via FastAPI `GET /api/runs/{id}/frames?scope=PRIVILEGED_ENGINE` (`tests/api/test_logistics_frame_authority.py`). |
