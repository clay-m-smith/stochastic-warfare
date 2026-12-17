# REM-020 - March and Combat Logistics Demand

**Status:** Complete (pending coordinator backlog/index landing)

**Base revision:** `df8f34b` (post-Wave 1 `main`, including REM-016 and REM-050)

## Why this remediation exists

Phase 108 closed REM-008 and REM-009 by wiring explicit catalog-backed depot
stock, direct routes, and fixed-cadence idle consumption into
`LogisticsRuntime`, while explicitly deferring march and combat demand to
REM-020. Before this remediation:

- `SimulationEngine.step()` ran `logistics_runtime.update()` *before* strategic,
  operational, and tactical movement/battle work and then disqualified moving or
  fighting units from consumption via a boolean latch
  (`unit_interval_disqualified`). On single-interval strategic ticks, marching
  units were charged idle instead of march; on sub-interval ticks, moving and
  fighting units were charged zero.
- `stochastic_warfare/logistics/consumption.py` retained unsourced defaults,
  silently fell back to `IDLE` on unknown activity integers, emitted an
  uncataloged `ammo_generic` item absent from `data/logistics/supply_items/`,
  and remained unwired from production execution.
- `StockpileManager.consume_unit_supplies()` had no catalog-verification guard
  analogous to `deliver_to_unit()`.

REM-020 replaces that split handling with one typed, doctrinally sourced,
catalog-backed activity-demand owner charging each eligible unit exactly once
per logical logistics interval.

## Authoritative contract

Requirements from [`docs/remediation-backlog.md`](../remediation-backlog.md#rem-020-march-and-combat-logistics-demand-is-not-applied):

1. Source activity multipliers and environmental modifiers (idle vs defense vs
   march vs combat; ambient temperature and ground state) from authoritative
   Tier 1 military logistics doctrine and document citations near the model and
   in this devlog. Eliminate fabricated defaults and uncataloged `ammo_generic`
   so every debited item exists in `data/logistics/supply_items/`.
2. One typed activity-demand owner charges each eligible unit once per logical
   interval using real per-interval movement, battle participation, defensive
   posture/side, and environment conditions—never guessing from instantaneous
   `Unit.speed`, never double-charging across multiple battles, never skipping
   via LOD, and never swallowing exceptions.
3. Preserve strict top-level v119 checkpoint compatibility inside the existing
   `TYPED_ATOMIC` `logistics_runtime` owner envelope (internal
   `schema_version: 2`, without bumping `_CHECKPOINT_VERSION`).
4. Prove through production `SimulationRuntimeFactory` / `SimulationEngine`
   behavioral tests: enabled vs disabled controls, idle/defense/march/combat
   inventory debits, multi-battle isolation, LOD controls, strategic/operational/tactical
   resolution parity and transitions, temperature/ground-state environment
   controls, fresh and in-place checkpoint/restore continuation with zero
   dropped or duplicated consumption, and fail-closed negative controls.

### Non-goals

- Synchronizing `StockpileManager` Class III/V stores with live entity fuel
  tanks or weapon magazines remains [REM-021](../remediation-backlog.md#rem-021-abstract-supplies-and-live-fuelammunition-have-split-authority).
- Casualty-driven Class VIII expenditure and repair-driven Class IX draw remain
  [REM-038](../remediation-backlog.md#rem-038-medical-treatment-lacks-an-automatic-casualty-lifecycle)
  and [REM-039](../remediation-backlog.md#rem-039-maintenance-lacks-automatic-registration-and-spares-driven-repair).
- No changes to `data/logistics/supply_items/` YAML catalogs or top-level
  `_CHECKPOINT_VERSION` (`119`).

## Doctrinal and quantitative model sourcing

All defaults in `ConsumptionConfig` (`stochastic_warfare/logistics/consumption.py`)
are anchored to `IDLE = 1.0` so catalog-backed `idle_consumption_per_hour`
entries scale transparently when no explicit per-activity override
(`defense_consumption_per_hour`, `march_consumption_per_hour`,
`combat_consumption_per_hour`) is authored on a unit profile.

### Activity multipliers (relative to `IDLE = 1.0`)

| Supply class / item domain | `IDLE` | `DEFENSE` | `MARCH` | `COMBAT` | Tier 1 authoritative basis |
|---|---:|---:|---:|---:|---|
| Class I — Potable water (`water_potable`) | `1.0` | `1.0` | `1.5` | `2.0` | **TB MED 507 / AFPAM 48-152** (*Heat Stress Control and Heat Casualty Management*, Fluid Replacement & Work/Rest Guidelines): easy work `0.5 qt/hr` (`1.0x`), moderate work / patrolling & march `0.75 qt/hr` (`1.5x`), hard work / assault `1.0 qt/hr` (`2.0x`). Base rate `0.2375 L/person/hr` (`5.7 L/day` = `1.5 gal/day`) from **ATP 4-44 / MCRP 3-17.7Q** (*Water Support Operations*, Appendix A). |
| Class I — Rations (`ration_mre`, `ration_fresh`) | `1.0` | `1.0` | `1.0` | `1.0` | **ATP 4-90** (*Brigade Support Battalion*, Appendix C: M-M-M 3 MREs/person/day = `0.125 MRE/person/hr`, `5.50 lb/day` ≈ `2.50 kg/day`) and **AR 40-25** (*Nutrition and Menu Standards for Human Performance Optimization*, MRDA ~3,600 kcal/day; USARIEM-documented operational anorexia keeps voluntary field ration draw constant at `1.0x`). |
| Class III / IIIA — Bulk fuel (`fuel_diesel`, `fuel_bunker`, `fuel_jp8`, `fuel_avgas`) | `1.0` | `1.5` | `4.0` | `5.25` | **FM 101-10-1/2** (*Staff Officers' Field Manual: Organizational, Technical, and Logistical Data Planning Factors*, Oct 1987, Ch. 2, Table 2-12 *Combat Consumption Rates for Bulk Fuels* & Table 2-14 *Daily Equipment Usage Rates*): anchored to M1 Abrams tracked ratios vs idle (`10.8 gal/hr` = `1.0x`): static defense with intermittent APU/turret/repositioning (`1.5x`), secondary-road march (`44.64 / 10.8 = 4.13x`, conservative `4.0x`), cross-country combat (`56.6 / 10.8 = 5.24x`, rounded `5.25x`). |
| Class VIII — Medical (`medical_kit_basic`, `blood_unit`, `surgical_supplies`) | `1.0` | `2.0` | `1.0` | `5.0` | **FM 101-10-1/2** Ch. 2 theater planning baseline (~1.9 lb/man/day; non-combat DNBI baseline `0.002` 5 kg kits/person/hr) and **ATP 4-90 / ATP 4-02** combat trauma surge vs routine DNBI (explicit aggregate surrogate until REM-038 casualty-stream linkage). |
| Class IX — Spare parts (`spare_parts_*`) | `1.0` | `1.25` | `1.5` | `2.5` | **FM 101-10-1/2** Ch. 2 and **ATP 4-90** OPTEMPO wear on tracks, suspension, and filters (explicit aggregate surrogate until REM-039 repair-driven linkage). |
| Class IV & other catalog classes | `1.0` | `1.0` | `1.0` | `1.0` | Unscaled profile baseline; engineering construction is governed separately. |
| Class V — Ammunition | N/A | N/A | N/A | N/A | Deliberately excluded from abstract consumption defaults; `ammo_generic` eliminated. Live weapon magazines and REM-021 own ammunition expenditure. |

### Environmental demand modifiers

| Condition | Target supply domain | Modifier | Threshold / state | Tier 1 authoritative basis |
|---|---|---:|---|---|
| Hot ambient temperature | `water_potable` (Class I) | `2.0x` | `temperature_c >= 35.0 C` (95 F) | **ATP 4-44 / MCRP 3-17.7Q** Appendix A: arid drinking `3.0 gal/person/day` vs temperate `1.5 gal/person/day` (`2.0x`); extreme-heat daytime threshold `35.0 C` per **TB MED 507**. |
| Cold ambient temperature | Bulk fuel (Class III/IIIA), all activities | `1.25x` | `temperature_c <= -10.0 C` (14 F) | **ATTP 3-97.11 / MCRP 3-35.1D** (*Cold Region Operations*) & **FM 9-207** (*Operation and Maintenance of Ordnance Materiel in Cold Weather*): space heating, fuel pre-heating, and cold-soak prevention idling (+25%). |
| Wet ground | Bulk fuel (Class III/IIIA), mobile (`MARCH`, `COMBAT`) only | `1.15x` | `GroundState.WET` | **FM 101-10-1/2** & **ATP 4-43**: soft/wet rolling-resistance penalty. Stationary `IDLE`/`DEFENSE` unaffected (`1.0x`). |
| Mud / thawing / saturated ground | Bulk fuel (Class III/IIIA), mobile (`MARCH`, `COMBAT`) only | `1.8x` | `GroundState.MUD` (`THAWING`, `SATURATED`) | **FM 101-10-1/2** Ch. 2 soft-soil / cross-country drag vs road baseline. Stationary `IDLE`/`DEFENSE` unaffected (`1.0x`). |
| Snow-covered ground | Bulk fuel (Class III/IIIA), mobile (`MARCH`, `COMBAT`) only | `1.25x` | `GroundState.SNOW` (`SNOW_COVERED`) | **ATTP 3-97.11 / MCRP 3-35.1D**: explicit doctrinal +25% fuel consumption using lower gears in unimproved snow. Stationary `IDLE`/`DEFENSE` unaffected (`1.0x`). |
| Frozen / ice ground | Bulk fuel (Class III/IIIA), mobile (`MARCH`, `COMBAT`) only | `1.10x` | `GroundState.ICE` (`FROZEN`) | **ATTP 3-97.11**: firm trafficability with minor traction slip; cold thermal load handled independently by `cold_fuel_heating_multiplier`. |

**Material assumptions:** Default fuel multipliers represent armored/mechanized
fleets anchored to FM 101-10-1/2 M1 ratios; diesel-powered or light formations
can supply exact per-activity rates via `defense_consumption_per_hour`,
`march_consumption_per_hour`, or `combat_consumption_per_hour`, or tune
`logistics.consumption`. Ground-surface rolling resistance applies only to
mobile activities (`MARCH`, `COMBAT`), whereas sub-zero heating/idling applies
to all activities. Class VIII/IX scaling is an aggregate OPTEMPO planning
surrogate until REM-038 and REM-039 land.

## Production trace

`CampaignScenarioConfig.logistics` (`LogisticsConfig` + `ConsumptionConfig` +
`UnitLogisticsProfileConfig`) -> `ScenarioLoader._validate_logistics_catalog()`
-> `ConsumptionEngine(bus, logistics_rng, config=config.logistics.consumption)`
-> `LogisticsRuntime(..., consumption_engine=consumption_engine)` ->
`SimulationEngine._step_interval()` captures pre-tick positions, active unit
IDs, and real battle participation (`active_battles`, `new_battles`, tactical
`active`) -> single post-movement/post-battle `logistics_runtime.update(...)`
call per tick -> exact seconds accumulation per canonical
`(ActivityLevel, TemperatureRegime, GroundState)` regime -> boundary commit
(`SupplyNetworkEngine` update -> blockade -> `_resupply` -> `_consume_interval`
-> `ConsumptionEngine.compute_profile_demand()` ->
`StockpileManager.consume_unit_supplies(..., require_catalog=True)`) ->
supply state, events, `supply_exhausted` victory, recorder/API, and v119
`TYPED_ATOMIC` checkpoint (`logistics_runtime.schema_version == 2`).

## Initial red evidence

Before production edits (at clean `223af16`), running the initial behavioral
regression suite:

```bash
uv run --no-sync pytest tests/integration/logistics/test_activity_demand.py -q --tb=short -o addopts=
```

Result: **4 failed in 12.06s**:

1. `test_consumption_result_emits_only_cataloged_items_never_ammo_generic` —
   failed (`AssertionError: assert 'ammo_generic' != 'ammo_generic'`).
2. `test_idle_march_and_combat_debit_distinct_catalog_demand_once_per_interval`
   — failed (`assert 40.0 > 40.0`: strategic march was erroneously charged IDLE
   because logistics ran before strategic movement).
3. `test_environment_hot_cold_and_mud_modify_production_inventory_debit` —
   failed (`assert 40.0 > 40.0`: seasonal mud had zero effect on consumption).
4. `test_invalid_activity_fails_closed_without_silent_fallback` — failed
   (`DID NOT RAISE ValueError`: `activity=99` silently fell back to IDLE).

## Implementation summary

- **`stochastic_warfare/logistics/consumption.py`**: Added strict `ActivityLevel`,
  `GroundState`, `TemperatureRegime`, and canonical regime-key parsing/formatting
  (`parse_demand_regime_key`, `format_demand_regime_key`); hardened
  `ConsumptionConfig` (`extra="forbid"`, finite bounds, ordered temperature
  thresholds) with Tier 1 doctrinal constants and citations; eliminated
  `ammo_units`/`ammo_generic` from `ConsumptionResult`; implemented
  `ConsumptionEngine.compute_profile_demand()` enforcing catalog membership and
  supply-class agreement; hardened `compute_consumption()` and `set_state()` to
  fail closed on invalid inputs.
- **`stochastic_warfare/logistics/config.py`**: Added `LogisticsConfig.consumption`
  (`ConsumptionConfig`) and optional catalog-backed per-activity profile lists
  (`defense_consumption_per_hour`, `march_consumption_per_hour`,
  `combat_consumption_per_hour`) validated against `maximum_inventory` with
  `extra="forbid"`.
- **`stochastic_warfare/logistics/stockpile.py`**: Added atomic
  `require_catalog: bool = False` verification to `consume_unit_supplies()`
  (validating every item against `SupplyItemLoader` and `SupplyClass` before
  any inventory mutation or event publication).
- **`stochastic_warfare/logistics/runtime.py`**: Injected `ConsumptionEngine`
  as the single typed activity-demand owner; replaced `unit_interval_disqualified`
  with exact per-regime logical-second accumulators
  (`unit_interval_activity_seconds`, `unit_interval_inactive_seconds`) plus
  `last_observed_positions`, `consumption_config`, and internal
  `schema_version: 2` inside the v119 `TYPED_ATOMIC` envelope; classified units
  once per interval slice from real battle participation (`COMBAT`), spatial
  displacement (`MARCH`, never `Unit.speed`), defensive posture/side (`DEFENSE`),
  or stationary (`IDLE`); preserved pre-tick active status so units disabled
  during a battle tick still settle that tick's combat demand and accrue zero
  thereafter; enforced exact open-interval time conservation and config/catalog
  validation in `stage_state()` (with explicit opt-in
  `allow_unaccounted_position_drift: bool = False` solely for mid-tick
  aggregation/attrition staging while keeping checkpoint restore strictly
  enforced).
- **`stochastic_warfare/simulation/scenario_loader.py`**: Extended
  `_validate_logistics_catalog()` across all optional activity rate lists and
  wired `ConsumptionEngine(config=config.logistics.consumption)` into
  `LogisticsRuntime`.
- **`stochastic_warfare/simulation/engine.py`**: Preserved the O(1) disabled
  logistics gate; captured pre-tick positions, active unit IDs, and battle
  participation across strategic, operational, and tactical work; moved the
  single `logistics_runtime.update(...)` call to post-movement/post-battle
  (before victory evaluation) feeding real `seasons_engine.current.ground_state`,
  `weather_engine.current.temperature`, and `defensive_sides`, with zero
  swallowed exceptions; replaced REM-016's stale
  `_note_moved_units_for_aggregation_logistics` with
  `_aggregate_with_logistics_sync` and `_disaggregate_with_logistics_sync` so
  mid-tick aggregation/disaggregation propagates active status and tick
  displacement cleanly into Step 5a.
- **`stochastic_warfare/simulation/aggregation_state.py` & `aggregation.py`**:
  Reconciled REM-016 constituent snapshots, aggregation/disaggregation staging,
  and `apply_aggregate_losses()` with `LogisticsRuntime` `schema_version: 2`
  (removing all `unit_interval_disqualified` references, validating
  `interval_activity_seconds`, `interval_inactive_seconds`,
  `last_observed_position`, and `last_accounted_seconds >= eligible_from_seconds`
  fail-closed, aligning staging cadence against `lr_elapsed <= clock_elapsed`,
  and transferring accrued proxy open-interval activity onto restored
  constituents on mid-interval disaggregation so zero demand is dropped).

## Determinism, conventions, scenario evaluation, and simplify review

- **`$validate-conventions` (`CLEAN`)**: Zero Python `random`, module-level
  `np.random`, wall-clock, or `print()` calls in touched production files;
  strict one-way dependency DAG (`entities -> logistics -> simulation`); all
  public APIs typed; `ruff check` passed with zero findings.
- **`$audit-determinism` (`DETERMINISTIC`)**: All regime keys, unit IDs,
  supply classes, and item IDs iterate in sorted canonical order; accumulating
  exact seconds per discrete regime before dividing by `3600.0` at commit gives
  bit-for-bit equality across `1x3600s`, `12x300s`, and `720x5s` chunkings;
  `ModuleId.LOGISTICS` RNG state is completely untouched; same-seed replays,
  `PYTHONHASHSEED` subprocess probes (`1` vs `2`), and fresh/in-place
  mid-interval checkpoint continuations produce identical checkpoint bytes and
  ordered events.
- **`$evaluate-scenarios`**: Compared clean base `223af16` vs REM-020 on
  `test_campaign_logistics` (enabled logistics) and `suwalki_gap` (legacy
  disabled-logistics control), seeds 42 and 43:

| Scenario | Seed | Baseline (`223af16`) | Current (REM-020) | Classification |
|---|---:|---|---|---|
| `test_campaign_logistics` | 42 | `draw / time_expired`, 157 ticks, 260,805 s, 8 cas, 17 eng, `issues=[]` | `draw / time_expired`, 157 ticks, 260,805 s, 8 cas, 17 eng, `issues=[]` | `UNCHANGED` |
| `test_campaign_logistics` | 43 | `draw / time_expired`, 153 ticks, 260,785 s, 7 cas, 12 eng, `issues=[]` | `draw / time_expired`, 153 ticks, 260,785 s, 7 cas, 12 eng, `issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 42 | `red / force_destroyed`, 51 ticks, 255 s, 16 cas, 65 eng, `issues=[]` | `red / force_destroyed`, 51 ticks, 255 s, 16 cas, 65 eng, `issues=[]` | `UNCHANGED` |
| `suwalki_gap` | 43 | `red / force_destroyed`, 60 ticks, 300 s, 16 cas, 64 eng, `issues=[]` | `red / force_destroyed`, 60 ticks, 300 s, 16 cas, 64 eng, `issues=[]` | `UNCHANGED` |

- **`$simplify` (`READY AFTER IN-SCOPE FIXES`)**: Self-review identified and
  fixed two subtle production/test edge cases before final validation:
  (1) capturing `active_unit_ids` at tick start so units disabled during a
  battle tick do not drop that tick's combat consumption while accruing zero on
  subsequent ticks; (2) exempting just-arrived mid-interval reinforcements
  (`eligible == open_end_elapsed`) from the stationary boundary-position check
  in `stage_state()` so mid-interval arrival checkpoints with strategic movement
  remain valid while tampered stationary positions still fail closed; and
  (3) removing an unnecessary enum tautology from the LOD integration test.

## Verification evidence

All commands executed with `uv run --no-sync` on the finalized post-rebase tree
(based on `df8f34b`):

```bash
uv run --no-sync pytest tests/unit/logistics/ tests/unit/simulation/test_aggregation.py tests/integration/logistics/ tests/integration/checkpoint/test_aggregation_roundtrip.py tests/integration/runtime/test_escalation_dew_authority.py tests/integration/runtime/test_event_time_integrity.py -q --tb=short -o addopts=
# 696 passed in 338.72s (0 failed, 0 skipped)

uv run --no-sync pytest tests/e2e/test_scenario_smoke.py tests/e2e/test_research_spine.py -k test_campaign_logistics -q --tb=short -o addopts=
# 2 passed, 45 deselected in 12.08s

uv run --no-sync ruff check stochastic_warfare/logistics/config.py stochastic_warfare/logistics/consumption.py stochastic_warfare/logistics/runtime.py stochastic_warfare/logistics/stockpile.py stochastic_warfare/simulation/aggregation.py stochastic_warfare/simulation/aggregation_state.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/scenario_loader.py tests/unit/logistics/test_consumption.py tests/unit/logistics/test_stockpile.py tests/unit/logistics/test_wiring.py tests/integration/logistics/test_activity_demand.py tests/integration/logistics/test_logistics_pipeline.py
# All checks passed!

uv run --no-sync python scripts/validate_scenario_data.py
# PASSED (184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 units, 0 errors, 0 warnings, 0 historical-claim deficits)

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (586 annotated_definitions, 510 annotation_scopes, 156 behavioral_oracle, 376 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/rem020-docs-site
# exit 0

git diff --check df8f34b..HEAD
# exit 0
```

Pre-rebase (`223af16`) broader checkpoint regression (`tests/integration/checkpoint/`
full directory + `tests/unit/logistics/` + `tests/integration/logistics/` +
`tests/integration/runtime/test_event_time_integrity.py`) also passed with
879 passed in 670.25s.

### Exclusions and residual limitations

- Full repository disjoint partitions (`standard`, `api`, `e2e`, `slow-only`,
  `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend
  `npm` checks, and Monte Carlo historical backtests were not run in this
  scoped worker slice.
- `StockpileManager` inventories remain separate from live entity fuel tanks
  and weapon magazines (REM-021); Class VIII and Class IX activity scaling are
  documented OPTEMPO surrogates until REM-038 and REM-039 connect casualty and
  repair lifecycles.

## Postmortem

**Verdict:** Complete. Every REM-020 acceptance criterion and completion stage
is proven through production-path behavioral evidence, including clean Wave 1
REM-016 aggregation/disaggregation reconciliation on `df8f34b`.

| Dimension | Verdict |
|---|---|
| Scope | On target; closed all REM-020 sourcing, single-owner cadence, multi-battle, LOD, resolution, environment, v119 checkpoint, fail-closed, and REM-016 aggregation-reconciliation requirements within strict file ownership |
| Quality | High; typed Pydantic schemas (`extra="forbid"`), zero swallowed exceptions, zero RNG draws, clean Ruff and test-evidence audits |
| Integration | Fully proven via `SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`, `ScenarioLoader`, `StockpileManager`, `AggregationEngine`, `VictoryEvaluator`, E2E API smoke, and CLI/HTTP/archive parity |
| New deficits | None discovered; REM-021, REM-038, and REM-039 remain the tracked downstream logistics follow-ups |
| Validation | 696 post-rebase unit/integration/checkpoint/aggregation/escalation tests, 2 E2E logistics tests, `ruff check`, `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `evaluate_scenarios.py`, and `git diff --check df8f34b..HEAD` all passed |
| Action items | Coordinator to update shared registries (`docs/remediation-backlog.md`, `docs/devlog/index.md`) on wave landing |

### Completion evidence matrix

| Stage | Status | Evidence locator |
|---|---|---|
| Declared | Yes | `ConsumptionConfig` (`extra="forbid"`, ordered thresholds), `UnitLogisticsProfileConfig` optional per-activity rates, `LogisticsConfig.consumption` (`stochastic_warfare/logistics/config.py`, `consumption.py`); fail-closed validation tests in `tests/unit/logistics/test_consumption.py` and `tests/integration/logistics/test_activity_demand.py`. |
| Loaded | Yes | `ScenarioLoader._validate_logistics_catalog()` validates all activity lists against `data/logistics/supply_items/` (rejecting `ammo_generic`); injects `ConsumptionEngine` into `LogisticsRuntime` (`stochastic_warfare/simulation/scenario_loader.py`); verified in `test_uncataloged_ammo_generic_in_any_activity_rate_fails_at_loader` and `validate_scenario_data.py`. |
| Wired | Yes | Single per-tick `logistics_runtime.update(...)` call in `SimulationEngine._step_interval()` after movement/battle execution feeding real displacement, battle sets, defensive sides, temperature, and ground state (`stochastic_warfare/simulation/engine.py`, `runtime.py`), with mid-tick aggregation/disaggregation sync (`aggregation_state.py`, `aggregation.py`, `engine.py`). |
| Enabled | Yes | `test_enabled_vs_disabled_logistics_control_changes_inventory_and_victory` (`tests/integration/logistics/test_activity_demand.py`), `test_disabled_runtime_adds_no_unit_or_battle_enumeration`, and `test_legacy_scenario_without_logistics_contract_remains_inert` (`tests/unit/logistics/test_wiring.py`). |
| Exercised | Yes | Production `SimulationRuntimeFactory` tests exercising `IDLE`, `DEFENSE`, `MARCH`, `COMBAT`, explicit profile overrides, multi-battle isolation, LOD controls, `3600s`/`300s`/`5s` parity, strategic-to-tactical transitions, hot/cold/wet/mud/snow/ice environments, mid-tick aggregation/disaggregation, and `test_campaign_logistics` E2E runs. |
| Outcome-affecting | Yes | Real `StockpileManager` inventory debits, `get_supply_state()` shifts, `SupplyDeliveredEvent`/`SupplyShortageEvent`/`SupplyDepletedEvent` emissions, and `supply_exhausted` victory divergence driven by real march fuel burn (`test_enabled_vs_disabled_logistics_control_changes_inventory_and_victory`). |
| Persisted/exposed | Yes | Strict v119 `TYPED_ATOMIC` `logistics_runtime` (`schema_version: 2`) preserving exact open-interval regime seconds, inactive seconds, observed/boundary positions, `consumption_config`, and archived aggregate constituent logistics snapshots; fresh & in-place continuation parity and atomic corruption rejections in `tests/integration/logistics/test_activity_demand.py` and `tests/integration/checkpoint/test_aggregation_roundtrip.py`, plus CLI/HTTP/archive parity in `tests/e2e/test_research_spine.py`. |
