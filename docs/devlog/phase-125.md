# Phase 125: Automatic Medical Lifecycle Integrity (REM-038)

- **Status**: Complete (implemented and verified on share worktree starting from `e1edac8`; shared registry landing updates listed for coordinator)
- **Remediation closed**: REM-038 (`docs/remediation-backlog.md`, Block 13)
- **Specification**: [medical-lifecycle.md](../specs/medical-lifecycle.md)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`; `medical_engine` upgraded from `LEGACY_CLONE` to `TYPED_ATOMIC`)

---

## 1. Objective and Contract

Prior to Phase 125, medical facility YAML definitions (`data/logistics/medical_facilities/{aid_station,field_hospital}.yaml`), Class VIII medical supply definitions (`data/logistics/supply_items/class_viii.yaml`), and `MedicalEngine` (`stochastic_warfare/logistics/medical.py`) had no production-loaded casualty pipeline:

1. `ScenarioLoader._create_loaders()` never loaded `MedicalFacilityLoader` (`data/logistics/medical_facilities/*.yaml`) and constructed `MedicalEngine(bus, logistics_rng, config=era_runtime_contract.medical_config())` with zero facilities, zero evacuation assets/routes, and no `StockpileManager` linkage.
2. `DefaultBattleEngagementExecutor` (`battle_engagement_executor.py`) only logged `logger.debug("%d casualties on %s", ...)` on battle hits without committing wounded crew into `Unit.personnel` or admitting them into `MedicalEngine`.
3. `MedicalEngine` had no evacuation movement/delay routing, no Golden Hour pre-hospital mortality hazard, no $M/M/c$ staff-team concurrency limit, no Role 1 $\to$ Role 2/3 onward stabilization/evacuation, and zero coupling to real `StockpileManager` Class VIII inventory.
4. `SimulationEngine._handle_return_to_duty()` called `unit.restore_crew_member(event.member_id)` unconditionally (even on `UnitStatus.DESTROYED` units, and overwriting `HEALTHY` back to `MINOR_WOUND`), while `SimulationEngine._update_environment()` stepped `medical_engine.update(dt / 3600.0, timestamp)` without live `units_by_id` or `stockpile_manager`.
5. `medical_engine` was classified `LEGACY_CLONE` in `context_checkpoint.py`, lacking atomic topology/occupancy/Class VIII/personnel split-brain validation on v119 restore.

Phase 125 closes `REM-038` with the following production contract (detailed in [medical-lifecycle.md](../specs/medical-lifecycle.md)):

- **Strict typed medical scenario configuration (`logistics/config.py`, `simulation/scenario_config.py`)**: Frozen Pydantic v2 models (`TriagePolicy`, `EvacuationMode`, `MedicalFacilityConfig`, `EvacuationAssetConfig`, `EvacuationRouteConfig`, `ClassVIIIConsumptionProfileConfig`, `MedicalLogisticsConfig`) under `CampaignScenarioConfig.logistics.medical` with `extra="forbid"`, `allow_inf_nan=False`, strict non-boolean numeric/int/bool validators, root-key misplacement guards, and default `enabled=False` so all 52 shipped scenarios remain strictly valid and unchanged. Intentionally excludes `treatment_hours_*` overrides so `EraRuntimeContract` remains the sole era duration-override authority.
- **Role 3 catalog completeness (`data/logistics/medical_facilities/rear_hospital.yaml`)**: Adds the Role 3 `REAR_HOSPITAL` catalog definition alongside `aid_station.yaml` (Role 1) and `field_hospital.yaml` (Role 2) so all three `MedicalFacilityType` echelons load cleanly from catalog YAML.
- **Fail-closed loader preflight (`simulation/scenario_loader.py`)**: Loads `MedicalFacilityLoader` in `_create_loaders()` and validates every facility type, terrain bound, `1 <= staff_count <= effective_capacity`, same-side `supply_depot_id`, evacuation asset/route side & ascending role ordering (`from.facility_type < to.facility_type`), inter-facility `max_range_m`, POI `unit_types`, pre-helicopter `AIR_MEDEVAC` era gates (`ancient_medieval`, `napoleonic`, `ww1`, `ww2`), and `SupplyItemLoader` `CLASS_VIII` item membership **before** unit construction or any RNG draw.
- **Atomic Class VIII stockpile authority (`logistics/stockpile.py`, `logistics/runtime.py`)**: Adds `CLASS_VIII_SUPPLY_CLASS`, `CANONICAL_CLASS_VIII_ITEMS`, `get_depot_class_viii_available()`, and atomic all-or-nothing `consume_depot_class_viii()` verifying same-side ownership, `condition > 0`, and catalog `CLASS_VIII` membership with zero partial debit on shortfall and `SupplyDepletedEvent` publication when depot Class VIII reaches zero; exposes `LogisticsRuntime.class_viii_depot_availability()` and runtime-only `bind_medical_engine()` / `medical_engine` property.
- **Single-commit battle casualty intake & logical-time lifecycle (`logistics/medical.py`, `simulation/battle_engagement_executor.py`, `simulation/engine.py`)**:
  - `battle_engagement_executor.py` commits direct-fire (`damage_fraction > 0` / behind-armor `DamageResult.casualties` / `ammo_cookoff`) and aggregate volley/archery casualties ONCE via `MedicalEngine.commit_battle_casualties(...)` only when `runtime_owned=True`, keying runtime records by canonical unit-scoped `f"{unit_id}::{member_id}"`, marking `KIA` directly on `Unit.personnel` without admitting dead crew, excluding already-in-care or permanently lost crew from re-injury, and archiving prior `RTD` episodes on re-injury.
  - Logical-time `MedicalEngine.update()` advances strictly on `ModuleId.LOGISTICS` RNG through: tick-size-invariant piecewise Golden Hour pre-treatment hazard ($P_{\text{DOW}} = -\mathrm{expm1}(-\Lambda)$), evacuation transit/loading delay & asset slot pooling, arrival diversion & bed overflow (`AWAITING_BED`), triage & Role 1 stabilization + onward evacuation to Role 2/3, $M/M/c$ `staff_count` queueing under `STANDARD_NATO` or `REVERSE_MASS_CASUALTY` triage policy, atomic `StockpileManager.consume_depot_class_viii()` (`AWAITING_SUPPLIES` on shortfall), era+catalog treatment scaling with overwhelm surge multipliers, release-before-event publication (preserving Wave 0 `5af1c31`), and authoritative `Unit.personnel` RTD/DOW synchronization (skipping `UnitStatus.DESTROYED` units).
- **v119 `TYPED_ATOMIC` persistence & aggregation coherence (`simulation/context_checkpoint.py`, `simulation/runtime_context.py`, `simulation/aggregation_state.py`)**: Upgrades `medical_engine` from `LEGACY_CLONE` to `TYPED_ATOMIC` inside v119 (`_CHECKPOINT_VERSION == 119` untouched) with owner-bound SHA-256-sealed `MedicalEngineStatePlan` staging/commit, cross-validating `configuration_fingerprint`, logical clock alignment, exact facility occupancy / `staff_count` / asset `in_transit_patients` conservation, Class VIII depot ownership and catalog items, chronology bounds, and live `Unit.personnel` injury states so any tamper or split-brain payload rolls back atomically; keeps `aggregation_state.py` fail-closed whenever `runtime_owned=True` or medical state is populated.

---

## 2. Authoritative Military Doctrine and Mathematical Basis

Full equations, dimensional checks, and parameter bounds are documented in [medical-lifecycle.md §2](../specs/medical-lifecycle.md#2-authoritative-military-doctrine-and-quantitative-model-basis).

### Tier 1 — Military Doctrine and Clinical Standards
- **FM 4-02**, *Army Health System* (HQ Department of the Army, Nov 2020) & **JP 4-02**, *Joint Health Services* (Joint Chiefs of Staff, Aug 2023): Roles 1–3 continuum of care (`AID_STATION` TCCC/triage/minor RTD/stabilization, `FIELD_HOSPITAL` forward surgical/resuscitation/blood banking, `REAR_HOSPITAL` theater hospitalization); theater Class VIII blood planning factor of **3.0 RBC units per initial WIA admission**.
- **ATP 4-02.2**, *Medical Evacuation* (HQ Department of the Army, Jul 2019): NATO/US IDME triage categories (`IMMEDIATE`/T1, `DELAYED`/T2, `MINIMAL`/T3, `EXPECTANT`/T4), MEDEVAC precedence (Priority I Urgent $\le 1\text{ h}$, Priority IA Urgent-Surgical, Priority II $\le 4\text{ h}$, Priority III $\le 24\text{ h}$), and multi-modal evacuation (`GROUND_AMBULANCE`, `AIR_MEDEVAC`, `LITTER_CARRY`).
- **ATP 4-02.1**, *Army Medical Logistics* (HQ Department of the Army, Jan 2015) & Defense Health Agency **JTS CPG #18**, *Damage Control Resuscitation*: Class VIII distribution from MEDLOG depots to Role 1–3 MTFs and early balanced blood/surgical resuscitation for severe/critical trauma.

### Tier 2 — Empirical Casualty Mortality and Queueing Theory
- **Kotwal et al. (2016)**, *"The Effect of a Golden Hour Policy on the Morbidity and Mortality of Combat Casualties"*, *JAMA Surgery* 151(1):15–24: Analysis of 21,089 combat casualties showing enforcing a 60-minute evacuation mandate reduced case fatality rate from 13.7% to 7.6% (~1.8× post-Golden-Hour mortality risk), grounding the `golden_hour_hours = 1.0` piecewise hazard escalation ($\alpha = 2.0$).
- **Bellamy (1984)**, *"The causes of death in conventional land warfare"*, *Military Medicine* 149(2):55–62: Pre-hospital hemorrhage accounts for ~87–90% of combat deaths, grounding pre-treatment deterioration hazards and organic `CrewRole.MEDIC` POI stabilization ($m_{\text{medic}} = 0.7$).
- **Gross, Shortle, Thompson, & Harris**, *Fundamentals of Queueing Theory* (4th/5th ed., Wiley): $M/M/c$ multiserver traffic intensity $\rho = \lambda/(c\mu)$, non-preemptive priority queueing (`STANDARD_NATO` vs `REVERSE_MASS_CASUALTY`), overwhelm surge penalties ($\rho_{\text{eff}} > 0.8$), and Erlang-$k$ treatment-duration distributions ($\mathrm{Gamma}(k, \mu^{-1}/k)$).

---

## 3. Production Red-to-Green Evidence

### Before Phase 125 (`e1edac8` baseline)
- `ScenarioLoader` never loaded `data/logistics/medical_facilities/*.yaml` and built `MedicalEngine` with `0` facilities, `0` evacuation assets/routes, and no `StockpileManager` coupling.
- `battle_engagement_executor.py` never committed battle wounded into `Unit.personnel` or `MedicalEngine` (`medical_engine.all_casualties()` remained empty after real production engagements).
- `StockpileManager` had no atomic Class VIII medical consumption method; depot Class VIII inventory remained untouched during engagements.
- `_checkpoint_owner_disposition("medical_engine")` was `CheckpointOwnerDisposition.LEGACY_CLONE`.

### After Phase 125
Factory-built production sessions (`SimulationRuntimeFactory.prepare_config -> PreparedScenario.build -> RuntimeSession -> SimulationEngine`) prove every REM-038 control on a real 4-vs-2 mechanized `us_m2a3_bradley` engagement (40 Blue crew, Role 1 `AID_STATION` + Role 2 `FIELD_HOSPITAL` + `blue_med_depot`):

- **Enabled vs disabled control**: `logistics.medical.enabled=False` creates `0` runtime facilities, admits `0` casualties, consumes `0.0` Class VIII (`100 / 100 / 50` untouched), and emits `0` medical events. `logistics.medical.enabled=True` loads `["blue_aid_1", "blue_csh_1"]`, admits real battle WIA automatically, debits all three Class VIII catalog items (`medical_kit_basic`, `blood_unit`, `surgical_supplies`), and emits `PersonnelCasualtyEvent`, `CasualtyEvacuatedEvent`, `CasualtyAdmittedEvent`, `CasualtyTreatedEvent`, and `ReturnToDutyEvent`.
- **Stocked vs depleted Class VIII control** (same 7 Blue battle casualties):
  - **Stocked depot**: consumes `-13.0 medical_kit_basic`, `-10.0 blood_unit`, `-3.0 surgical_supplies`; achieves `5 RTD`, `0 DOW`, `33 healthy`, `3 KIA`, `35/40 effective` crew.
  - **Depleted depot (`0.0` Class VIII)**: emits `MedicalSupplyShortageEvent` and `CasualtyDiedOfWoundsEvent` (`0 ReturnToDutyEvent`), yielding `0 RTD`, `4 DOW`, `30 healthy`, `7 KIA`, `33/40 effective` crew.
- **Ample (`20` beds / `10` staff) vs overwhelmed (`1` bed / `1` staff) Role 1 capacity control** (80 ticks):
  - **Ample**: `0` `MedicalCapacityOverflowEvent`, `3 RTD`, `2 DOW`, `33 healthy`, `5 KIA`.
  - **Overwhelmed**: emits `MedicalCapacityOverflowEvent`, `0 RTD`, `3 DOW`, `30 healthy`, `6 KIA`.
- **Golden Hour evacuation delay control (`AIR_MEDEVAC` 65 m/s vs slow `LITTER_CARRY` 0.25 m/s, `condition=0.5`)**:
  - **AIR_MEDEVAC**: `0 DOW`, serious/critical casualties reach surgical care within the Golden Hour (`blood_unit: 90.0`, `surgical_supplies: 47.0`, `3 KIA`).
  - **Slow litter carry**: `3 DOW` en route beyond the Golden Hour (`blood_unit: 100.0`, `surgical_supplies: 50.0` unreached, `5 KIA`).
- **Single-commit personnel conservation**: Tick-by-tick inspection across 120 ticks confirms zero double-counting between `Unit.personnel` and `MedicalEngine`, exact facility `current_patients <= capacity`, and exact evacuation asset `in_transit_patients <= patient_capacity`.
- **FastAPI exposure**: Real `POST /api/scenarios/validate` + `POST /api/runs/from-config` + `GET /api/runs/{id}/events` exposes `CasualtyEvacuatedEvent`, `CasualtyAdmittedEvent`, `CasualtyTreatedEvent`, and `ReturnToDutyEvent`.
- **v119 `TYPED_ATOMIC` continuation, cross-process invariance, & rollback**: Fresh and in-place restores from active `IN_TREATMENT` checkpoints match byte-for-byte at `T` and `T + 160` through RTD/DOW completion; `PYTHONHASHSEED=1` vs `999` subprocess runs produce identical **301,461-byte** v119 checkpoints (`SHA-256 7acde4196d187bc2aef0e4f957e35a482ac46c411106f18b2ba5eb97afafc953`); all 16 tamper/split-brain payloads (including `Unit.personnel` healthy/KIA/critical mismatches, missing/non-Class-VIII consumption, occupancy/transit/clock/fingerprint/chronology tampering) reject atomically with zero live state mutation.

---

## 4. Implementation Summary

### Files Modified / Added (17 files, strictly within `#88` file ownership)

- **Catalog Data (1)**:
  - `data/logistics/medical_facilities/rear_hospital.yaml`: Role 3 `REAR_HOSPITAL` catalog definition (`default_capacity: 150`, `treatment_hours_minor: 2.0`, `serious: 6.0`, `critical: 18.0`).
- **Production Logistics & Medical Core (4)**:
  - `stochastic_warfare/logistics/config.py`: `TriagePolicy`, `EvacuationMode`, `MedicalFacilityConfig`, `EvacuationAssetConfig`, `EvacuationRouteConfig`, `ClassVIIIConsumptionProfileConfig`, `MedicalLogisticsConfig`, and `LogisticsConfig.medical` (`medical.enabled -> logistics.enabled`).
  - `stochastic_warfare/logistics/stockpile.py`: `CLASS_VIII_SUPPLY_CLASS`, `CANONICAL_CLASS_VIII_ITEMS`, `get_depot_class_viii_available()`, and atomic catalog-verified `consume_depot_class_viii()`.
  - `stochastic_warfare/logistics/runtime.py`: `ClassVIIIAvailability`, `class_viii_depot_availability()` (using public `StockpileManager.get_depot()`), and runtime-only `bind_medical_engine()` / `medical_engine`.
  - `stochastic_warfare/logistics/medical.py`: Full Phase 125 `MedicalEngine` (`casualty_key`, `EvacuationAsset`, `EvacuationRoute`, `CasualtyAdmittedEvent`, `CasualtyDiedOfWoundsEvent`, `MedicalSupplyShortageEvent`, `MedicalCapacityOverflowEvent`, `MedicalEvacuationFailedEvent`, `BattleCasualtyCommitResult`, `MedicalEngineStatePlan`, `commit_battle_casualties()`, piecewise Golden Hour hazard, multi-echelon evacuation & triage, $M/M/c$ staff queueing, atomic Class VIII consumption, authoritative `Unit.personnel` synchronization, and v119 `TYPED_ATOMIC` `get_state()`/`stage_state()`/`commit_state()`/`set_state()`) while preserving legacy `runtime_owned=False` and Wave 0 (`5af1c31`) invariants.
- **Production Simulation Boundary & Checkpointing (7)**:
  - `stochastic_warfare/simulation/scenario_config.py`: Root-key misplacement guard (`_looks_like_medical_key`) and cross-side/depot/terrain/unit-type validation for `self.logistics.medical`.
  - `stochastic_warfare/simulation/scenario_loader.py`: `MedicalFacilityLoader` loading, fail-closed `_validate_medical_topology()` preflight prior to force/RNG construction, runtime-owned `MedicalEngine` construction preserving `EraRuntimeContract` treatment durations, and `logistics_runtime.bind_medical_engine(medical_engine)`.
  - `stochastic_warfare/simulation/battle_engagement_executor.py`: Scoped strictly to wounded-admission hooks (direct-fire and aggregate volley/archery) using static `ctx.logistics_runtime.medical_engine` capability access.
  - `stochastic_warfare/simulation/engine.py`: Scoped strictly to `_handle_return_to_duty` (skips `UnitStatus.DESTROYED`, idempotent for `runtime_owned`) and `_update_environment` (`medical_engine.update(..., units_by_id=..., stockpile_manager=..., elapsed_hours=...)`).
  - `stochastic_warfare/simulation/context_checkpoint.py`: Upgraded `"medical_engine"` to `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (`_CHECKPOINT_VERSION == 119` untouched).
  - `stochastic_warfare/simulation/runtime_context.py`: Added `medical_facility_loader` field, capture-time `medical_engine.stage_state(...)` preflight, and restore-time atomic `stage_state()` / `commit_state()` cross-validating staged `units_by_side`, clock elapsed time, and depot sides.
  - `stochastic_warfare/simulation/aggregation_state.py`: Tightened `_owner_has_populated_state("medical_engine", ...)` to fail closed whenever `runtime_owned=True` or any facility/casualty/evacuation/archived state is present.
- **Tests (3)**:
  - `tests/unit/logistics/test_medical_lifecycle.py` (13 unit tests: catalog/schema validation, Class VIII stockpile atomicity, Golden Hour tick-size invariance, reverse mass-casualty triage, shortage/overflow/severed-route events, and single-commit Role 1 $\to$ Role 2 RTD).
  - `tests/integration/logistics/test_medical_lifecycle.py` (8 production `SimulationRuntimeFactory`/`SimulationEngine`/FastAPI tests covering enabled vs disabled, stocked vs depleted Class VIII, ample vs overwhelmed bed/staff capacity, `AIR_MEDEVAC` vs slow litter Golden Hour delay, tick-by-tick personnel conservation, preflight rejection, deterministic `LOGISTICS` RNG replay, and FastAPI `/api/runs/{id}/events`).
  - `tests/integration/checkpoint/test_medical_continuation.py` (20 tests: v119 & `TYPED_ATOMIC` disposition, fresh & in-place byte-identical continuation, cross-process `PYTHONHASHSEED` invariance, 16-case tamper/split-brain atomic rollback matrix, and aggregation fail-closed guard).
- **Documentation (2)**:
  - `docs/specs/medical-lifecycle.md`
  - `docs/devlog/phase-125.md`

---

## 5. Scenario Evaluation Comparison (`$evaluate-scenarios`)

Five representative shipped scenarios (logistics campaign, modern combined arms, air/FOW, maritime/joint, and armored desert) were evaluated via `scripts/evaluate_scenarios.py --seed 42 --no-details` on clean baseline `e1edac8` (detached worktree) vs Phase 125:

| Scenario | Ticks | Casualties | Engagements | Total Events | Victory | Issues | Non-Timing Fields Checked | Delta vs `e1edac8` |
|---|---:|---:|---:|---:|---|---:|---:|---|
| `test_campaign_logistics` | 157 | 8 | 17 | 222 | `draw (time_expired)` | 0 | 39/39 | **Exact match** (`UNCHANGED`) |
| `suwalki_gap` | 51 | 16 | 65 | 492 | `red (force_destroyed)` | 0 | 39/39 | **Exact match** (`UNCHANGED`) |
| `bekaa_valley_1982` | 46 | 9 | 52 | 136 | `blue (force_destroyed)` | 0 | 39/39 | **Exact match** (`UNCHANGED`) |
| `taiwan_strait` | 111 | 10 | 33 | 603 | `blue (force_destroyed)` | 0 | 39/39 | **Exact match** (`UNCHANGED`) |
| `73_easting` | 360 | 1 | 0 | 120 | `blue (time_expired)` | 0 | 39/39 | **Exact match** (`UNCHANGED`) |

All 5 scenarios matched on 39/39 non-timing semantic fields with zero regressions and zero issues.

---

## 6. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Replaced dynamic `getattr(ctx, ...)` lookups in `battle_engagement_executor.py` with direct typed `ctx.logistics_runtime.medical_engine` access (resolving the `test_battle_executor_boundaries.py` static capability boundary check) and replaced private `self._stockpile._depots` access in `logistics/runtime.py` with public `self._stockpile.get_depot(depot_id)`. Verdict: **CLEAN**.
- **`$validate-conventions`**: Static diff audit across all 11 touched production Python files verified zero `import random`, zero `np.random`, zero wall-clock calls (`datetime.now`/`utcnow`/`time.time`), zero `print()`, ENU meter coordinates, strict `extra="forbid"` + `allow_inf_nan=False` Pydantic models, and clean `ruff check` (0 issues across all 14 touched Python files). Verdict: **CLEAN**.
- **`$audit-determinism`**: Verified sole `ModuleId.LOGISTICS` RNG authority (`test_deterministic_replay_and_logistics_rng_authority`), sorted canonical iteration over facilities/assets/routes/casualties/Class VIII items, tick-size-invariant cumulative Golden Hour survival probability (`test_golden_hour_hazard_is_tick_size_invariant`), and byte-identical 301,461-byte v119 checkpoints across `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` (`SHA-256 7acde4196d187bc2aef0e4f957e35a482ac46c411106f18b2ba5eb97afafc953`). Verdict: **DETERMINISTIC**.
- **`$cross-doc-audit`**: Reconciled `docs/specs/medical-lifecycle.md` and `docs/devlog/phase-125.md` against source, tests, `scripts/validate_scenario_data.py` (0 claim audit deficits), `scripts/validate_docs_links.py`, and `mkdocs build --strict`. Shared registry updates (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`, `docs/specs/checkpoint-state.md`) are documented for coordinator landing per strict file ownership.

---

## 7. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/logistics/config.py` (`TriagePolicy`, `EvacuationMode`, `MedicalFacilityConfig`, `EvacuationAssetConfig`, `EvacuationRouteConfig`, `ClassVIIIConsumptionProfileConfig`, `MedicalLogisticsConfig`, `LogisticsConfig.medical`); `data/logistics/medical_facilities/{aid_station,field_hospital,rear_hospital}.yaml`; `stochastic_warfare/logistics/medical.py` (`CasualtyAdmittedEvent`, `CasualtyDiedOfWoundsEvent`, `MedicalSupplyShortageEvent`, `MedicalCapacityOverflowEvent`, `MedicalEvacuationFailedEvent`, `MedicalEngineStatePlan`). |
| `L` (Loaded) | **Yes** | `stochastic_warfare/simulation/scenario_loader.py` (`MedicalFacilityLoader` in `_create_loaders()`, fail-closed `_validate_medical_topology()` preflight, runtime-owned `MedicalEngine` construction & binding); verified by `scripts/validate_scenario_data.py` (52/52 scenarios, 8390/8390 units) and `test_preflight_rejects_invalid_medical_topology_before_rng` in `tests/integration/logistics/test_medical_lifecycle.py`. |
| `W` (Wired) | **Yes** | `stochastic_warfare/simulation/battle_engagement_executor.py` (direct-fire + aggregate wounded hooks) -> `MedicalEngine.commit_battle_casualties()` -> `SimulationEngine._update_environment()` -> `MedicalEngine.update()` -> `StockpileManager.consume_depot_class_viii()` -> `Unit.personnel` + `SimulationEngine._handle_return_to_duty()` -> `context_checkpoint.py` / `runtime_context.py` (`TYPED_ATOMIC`). |
| `E` (Enabled/Disabled) | **Yes** | `test_enabled_vs_disabled_medical_production_controls` and `test_preflight_rejects_invalid_medical_topology_before_rng` in `tests/integration/logistics/test_medical_lifecycle.py`; 5/5 shipped scenarios unchanged with default `logistics.medical.enabled=False`. |
| `X` (Exercised) | **Yes** | `tests/integration/logistics/test_medical_lifecycle.py` (8 production-path `SimulationRuntimeFactory`/`SimulationEngine`/FastAPI tests) and `tests/integration/checkpoint/test_medical_continuation.py` (20 v119 continuation, cross-process, tamper/split-brain, and aggregation tests) running real combat, depots, facilities, and recorder (zero mocks). |
| `O` (Observable Outcome) | **Yes** | `test_stocked_vs_depleted_class_viii_changes_consumption_rtd_dow_and_unit_strength`, `test_ample_vs_overwhelmed_capacity_and_staff_changes_outcomes`, `test_air_medevac_vs_slow_litter_golden_hour_mortality_control`, and `test_single_commit_personnel_conservation_and_no_double_counting` prove real Class VIII depletion across all 3 catalog items AND observable Blue `Unit.personnel` effective/healthy/KIA strength and RTD vs DOW outcome deltas. |
| `P` (Persisted / Exposed) | **Yes** | `test_fastapi_exposes_automatic_medical_lifecycle_events` (`POST /api/scenarios/validate`, `POST /api/runs/from-config`, `GET /api/runs/{id}/events`), `test_checkpoint_version_and_typed_atomic_disposition`, `test_v119_fresh_and_inplace_medical_continuation_byte_identical`, `test_cross_process_pythonhashseed_checkpoint_byte_invariance` (`301,461` bytes), 16-case `test_v119_medical_tamper_and_split_brain_fail_closed_atomically`, and `test_aggregation_fails_closed_for_runtime_owned_medical_engine`. |

---

## 8. Exact Verification Commands, Results, and Exclusions

All commands executed in the prepared `.venv` with `uv run --no-sync`:

1. `uv run --no-sync pytest tests/unit/logistics/ tests/integration/logistics/ tests/integration/checkpoint/test_medical_continuation.py tests/integration/checkpoint/test_era_contract.py tests/integration/checkpoint/test_aggregation_roundtrip.py tests/unit/checkpoint/test_subsystem_state.py tests/unit/checkpoint/test_engine_registration.py tests/unit/simulation/test_engine_event_handlers.py tests/unit/core/test_event_feedback.py tests/unit/environment/test_runtime_subsystems.py tests/integration/runtime/test_era_override_execution.py tests/contracts/serialization/ tests/unit/core/test_rng_policy.py -q --tb=short -o addopts=`
   -> **890 passed, 10 warnings in 429.57s (0:07:09)** (0 failed, 0 skipped; the 10 warnings are pre-existing explicit seed-override `UserWarning`s in `tests/integration/runtime/test_era_override_execution.py`).
2. `uv run --no-sync ruff check stochastic_warfare/logistics/config.py stochastic_warfare/logistics/medical.py stochastic_warfare/logistics/runtime.py stochastic_warfare/logistics/stockpile.py stochastic_warfare/simulation/aggregation_state.py stochastic_warfare/simulation/battle_engagement_executor.py stochastic_warfare/simulation/context_checkpoint.py stochastic_warfare/simulation/engine.py stochastic_warfare/simulation/runtime_context.py stochastic_warfare/simulation/scenario_config.py stochastic_warfare/simulation/scenario_loader.py tests/unit/logistics/test_medical_lifecycle.py tests/integration/logistics/test_medical_lifecycle.py tests/integration/checkpoint/test_medical_continuation.py`
   -> **All checks passed!** (exit 0).
3. `uv run --no-sync python scripts/validate_scenario_data.py`
   -> **PASSED** (`51` sensors, `184` units, `442/442` registry keys, `11` constellations, `3` ASAT weapons, `52` scenarios, `8390/8390` initial units, `1128/1128` overrides, `0` claim audit deficits, `0` errors, `0` warnings).
4. `uv run --no-sync python scripts/validate_test_evidence.py`
   -> **exit 0** (`587` annotated definitions, `511` annotation scopes, `157` `behavioral_oracle`, `376` `structural_only`).
5. `PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999` subprocess deterministic replay (`test_medical_continuation` fixture, seed `42`, tick `29`)
   -> **EXACT MATCH (`301,461` bytes, `SHA-256 7acde4196d187bc2aef0e4f957e35a482ac46c411106f18b2ba5eb97afafc953`)**.
6. `scripts/evaluate_scenarios.py --seed 42 --no-details` across `test_campaign_logistics`, `suwalki_gap`, `bekaa_valley_1982`, `taiwan_strait`, `73_easting`
   -> **5/5 OK, 39/39 non-timing semantic fields exact match vs `e1edac8` baseline**.
7. `uv run --no-sync python scripts/validate_docs_links.py` -> **exit 0**.
8. `uv run --no-sync mkdocs build --strict --site-dir /tmp/phase125-docs-site` -> **exit 0** (cleaned up).
9. `git diff --check` -> **exit 0**.

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks (zero `api/*`/`frontend/*` edits), full 52-scenario evaluation sweep, and Monte Carlo studies were not run in this worker slice.

---

## 9. Residual Limitations

1. **Shipped scenario YAMLs retain default `logistics.medical.enabled = False`**: All 52 shipped scenarios keep default disabled automatic medical topology to preserve baseline shipped scenario behavior; authoring per-scenario medical facility topologies on shipped campaign YAMLs is future scenario-design work.
2. **In-transit MEDEVAC interdiction and blood cold-chain spoilage**: Evacuation assets operate on declared route conditions (`route.condition in [0, 1]`) and depot operational health (`depot.condition > 0`), without modeling direct enemy kinetic interdiction of individual ambulances/helicopters in flight or refrigerated blood shelf-life expiration inside facilities.
3. **Role 4 strategic theater-to-CONUS airlift**: `PERMANENT_LOSS` casualties represent evacuated non-RTD losses leaving theater combat strength without simulating inter-theater strategic airlift scheduling.
4. **Indirect-fire artillery area casualties**: `DefaultBattleEngagementExecutor` wires automatic battle casualty intake for direct-fire (`damage_result`) and aggregate volley/archery hits; indirect-fire `apply_indirect_fire_result()` lives inside unowned `stochastic_warfare/simulation/battle.py` and remains an optional additive follow-up hook for the coordinator/battle owner if indirect-fire crew-level WIA admission is desired alongside direct-fire/aggregate intake.

---

## Postmortem

### Verdict
- **Scope**: On target — all 6 Phase 125 / `REM-038` requirements delivered strictly within `#88` file ownership; `_CHECKPOINT_VERSION` preserved at `119`; zero edits to forbidden or shared registry files.
- **Quality**: High — strict Pydantic v2 medical schema, fail-closed `ScenarioLoader` preflight, sourced doctrinal/mathematical mechanics (FM 4-02 / JP 4-02 / ATP 4-02.2 / ATP 4-02.1 / JTS CPG #18 / Kotwal et al. 2016 / Bellamy 1984 / Gross et al.), atomic Class VIII stockpile debit, single-commit unit-scoped casualty accounting, v119 `TYPED_ATOMIC` staging/commit with 16-case split-brain rollback, and zero lint/data/evidence/docs defects.
- **Integration**: Fully proven through `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> DefaultBattleEngagementExecutor -> MedicalEngine -> StockpileManager -> Unit.personnel -> SimulationRecorder -> FastAPI /api/runs/{id}/events` with paired enabled/disabled, stocked/depleted Class VIII, ample/overwhelmed capacity, `AIR_MEDEVAC`/slow-litter Golden Hour, fresh/in-place v119 continuation, and cross-process determinism controls.
- **Action items for coordinator landing** (shared registry files intentionally untouched by worker):
  1. `docs/remediation-backlog.md`: update `REM-038` summary row and `## REM-038` section to **Closed** in Phase 125 (`D=Yes, L=Yes, W=Yes, E=Yes, X=Yes, O=Yes, P=Yes`) linking `[Phase 125 postmortem](devlog/phase-125.md#postmortem)`.
  2. `docs/development-phases-block13.md`: update `## Phase 125 - Automatic Medical Lifecycle Integrity` status from **Not started** to **Complete** (`REM-038` closed).
  3. `docs/devlog/index.md`: add Phase 125 entry linking `[phase-125.md](phase-125.md)`.
  4. `mkdocs.yml`: add `- Medical Lifecycle: specs/medical-lifecycle.md` under Specs navigation (if desired alongside `specs/c2-communications-topology.md`).
  5. `docs/specs/checkpoint-state.md`: move `medical_engine` from `LEGACY_CLONE` to `TYPED_ATOMIC` inside v119.

### What Went Well
- Keeping `EraRuntimeContract` as the sole authority for era-level `treatment_hours_*` while multiplying by catalog `MedicalFacilityDefinition.treatment_hours_*` preserved 100% compatibility with Phase 114 era-override and `EraRuntimeContract` checkpoint invariants.
- Binding `medical_engine` onto `LogisticsRuntime` (`bind_medical_engine()` / `medical_engine`) let `DefaultBattleEngagementExecutor` access the runtime-owned medical engine cleanly through the already-declared frozen `ctx.logistics_runtime` capability without touching `battle.py` or `battle_executor_contracts.py`.
- Reusing `SupplyInventory.consume()` key-retention semantics preserved `LogisticsRuntime.stage_state()`'s exact `depot_pairs == contract.inventory_items` invariant even when Class VIII depots were completely exhausted during combat.

### Surprises and Course Corrections
- **Unit-local crew IDs (`crew-0000`, `crew-0001`, ...)**: `UnitLoader` assigns `crew-0000..N` independently per unit, causing cross-unit key collisions if keyed by bare `member_id`. Keying runtime-owned `MedicalEngine._casualties` by composite `casualty_key(unit_id, member_id) = f"{unit_id}::{member_id}"` eliminated cross-unit/cross-side collisions while keeping legacy `runtime_owned=False` bare-ID callers intact.
- **`BattleEngagementRuntime` static capability contract**: `tests/contracts/serialization/test_battle_executor_boundaries.py` AST-audits `battle_engagement_executor.py` against `getattr(ctx, ...)`. Switching the four wounded-admission hooks to direct `ctx.logistics_runtime.medical_engine` resolved the boundary test cleanly and simplified the hooks.
- **Destroyed-unit RTD safety and idempotence**: `Unit.restore_crew_member()` defaults to `InjuryState.MINOR_WOUND` and overwrites even `HEALTHY` members; making `_apply_unit_personnel_disposition` and `_handle_return_to_duty` skip `UnitStatus.DESTROYED` units and preserve `HEALTHY` prevents reviving destroyed vehicles or downgrading healed minor wounds.

### Guardrails for Future Phases
- Always pass unit-scoped `unit_id` when querying runtime-owned `MedicalEngine` records (`get_casualty(member_id, unit_id=unit_id)`, `is_member_in_care`, `is_member_permanently_unavailable`).
- Never introduce `getattr(ctx, ...)` inside `battle_engagement_executor.py`; expose any new executor capability statically on `BattleEngagementRuntime` or an existing frozen runtime capability.
- Keep all medical event dataclass fields JSON-native scalars so live `SimulationRecorder` state and restored v119 checkpoints stay byte-identical.
