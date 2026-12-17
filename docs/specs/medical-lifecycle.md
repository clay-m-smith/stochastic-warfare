# Automatic Medical Lifecycle Integrity Specification (Phase 125 / REM-038)

## 1. Purpose and Scope

This specification defines the production contract for **Phase 125 / REM-038 (Automatic Medical Lifecycle Integrity)**.
It replaces manual-only medical test setup with an opt-in, strictly typed, production-loaded automatic battlefield casualty lifecycle:

1. Strict typed medical scenario configuration under `CampaignScenarioConfig.logistics.medical` backed by `data/logistics/medical_facilities/*.yaml` and `data/logistics/supply_items/class_viii.yaml`.
2. Fail-closed `ScenarioLoader` preflight of facilities, capacities, staffing, Class VIII supply depot links, evacuation assets/routes, era gates, and catalog references before runtime construction or RNG consumption.
3. Single-commit battle casualty intake from `battle_engagement_executor.py` into authoritative `Unit.personnel` and `MedicalEngine` without double-counting KIA, wounded strength, or active crew.
4. Logical-time progression of evacuation movement/delay, Golden Hour pre-hospital mortality hazard, Role 1–3 multi-echelon care, triage scheduling, $M/M/c$ bed and staff capacity queueing, atomic `StockpileManager` Class VIII consumption, treatment, return-to-duty (`RTD`), died-of-wounds (`DIED_OF_WOUNDS`), permanent loss (`PERMANENT_LOSS`), and capacity/supply/evacuation failure dispositions on `ModuleId.LOGISTICS` RNG authority.
5. Upgrading `medical_engine` from `LEGACY_CLONE` to `TYPED_ATOMIC` inside checkpoint version `119` (`_CHECKPOINT_VERSION` unchanged), with atomic split-brain cross-validation against live `Unit.personnel`, facility occupancy/staffing, evacuation assets, and Class VIII depot inventory.

When `logistics.medical.enabled` is `False` (the default for all 52 shipped scenarios), automatic battle-casualty intake and facility topology are inactive, zero `ModuleId.LOGISTICS` RNG draws are added, and legacy manual Phase 114 era-override tests continue to pass unchanged.

---

## 2. Authoritative Military Doctrine and Quantitative Model Basis

Every behavioral rule and default parameter maps to traceable Tier 1 or Tier 2 sources:

| Mechanism | Authoritative Source | Tier | Section / Finding | Contract Mapping |
|---|---|---|---|---|
| Roles of Care (Role 1–3 continuum) | U.S. Army **FM 4-02**, *Army Health System* (Nov 2020); Joint Chiefs of Staff **JP 4-02**, *Joint Health Services* (Aug 2023) | Tier 1 | Ch. 1–2 (Roles 1–4 capabilities; principles of conformity, proximity, continuity, control) | `AID_STATION` (Role 1: TCCC, triage, minor definitive care, stabilization & onward evacuation); `FIELD_HOSPITAL` (Role 2/3: forward surgical/resuscitation, blood banking, holding); `REAR_HOSPITAL` (Role 3: theater hospitalization) |
| Triage categories (T1–T4) & MEDEVAC precedence | U.S. Army **ATP 4-02.2**, *Medical Evacuation* (Jul 2019); **FM 4-02** | Tier 1 | Ch. 1–2 (IDME triage: Immediate/T1, Delayed/T2, Minimal/T3, Expectant/T4; MEDEVAC Priority I Urgent $\le 1\text{ h}$, Priority IA Urgent-Surgical, Priority II $\le 4\text{ h}$, Priority III $\le 24\text{ h}$) | `TriagePriority`: `IMMEDIATE (0) > DELAYED (1) > MINIMAL (2) > EXPECTANT (3)`; `STANDARD_NATO` clinical priority vs `REVERSE_MASS_CASUALTY` overwhelm policy; `GROUND_AMBULANCE`, `AIR_MEDEVAC` (modern-era gated), `LITTER_CARRY` |
| Golden Hour mortality & pre-hospital hemorrhage curve | R. S. Kotwal et al., *"The Effect of a Golden Hour Policy on the Morbidity and Mortality of Combat Casualties"*, *JAMA Surgery* 151(1):15–24 (2016); R. F. Bellamy, *"The causes of death in conventional land warfare"*, *Military Medicine* 149(2):55–62 (1984) | Tier 2 | Kotwal (2016): 21,089 casualties; enforcing 60-min mandate reduced CFR from 13.7% to 7.6% (~1.8× post-Golden-Hour risk) and KIA from 16.0% to 9.9%. Bellamy (1984): ~87–90% deaths occur pre-hospital, dominated by rapid hemorrhage; TCCC point-of-injury care reduces preventable pre-hospital death | Tick-size-invariant piecewise continuous-time hazard $\Lambda(t_0, t_1) = m_{\text{care}} \lambda_0(s) (\Delta\tau_{\text{pre}} + \alpha \Delta\tau_{\text{post}})$ split at `golden_hour_hours = 1.0`, $\alpha = 2.0$, $P_{\text{DOW}} = -\mathrm{expm1}(-\Lambda)$; organic `CrewRole.MEDIC` applies $m_{\text{medic}} = 0.7$ at POI |
| Class VIII planning factors & Damage Control Resuscitation | **JP 4-02** (*Joint Health Services*); U.S. Army **ATP 4-02.1** (*Army Medical Logistics*, Jan 2015); Defense Health Agency **JTS CPG #18** (*Damage Control Resuscitation*) | Tier 1 | JP 4-02 theater blood planning factor: **3.0 RBC units** per initial WIA admission; JTS DCR CPG #18 early balanced blood transfusion + surgical hemorrhage control; ATP 4-02.1 Class VIII distribution from MEDLOG depots to Role 1–3 MTFs | Facility linked to same-side `StockpileManager` depot via `supply_depot_id`; catalog items from `data/logistics/supply_items/class_viii.yaml`: `minor`: `{medical_kit_basic: 1.0}`, `serious`: `{medical_kit_basic: 1.0, blood_unit: 2.0, surgical_supplies: 0.5}`, `critical`: `{medical_kit_basic: 2.0, blood_unit: 3.0, surgical_supplies: 1.0}`, `stabilization`: `{medical_kit_basic: 1.0}` |
| $M/M/c$ priority queueing, overwhelm surge & Erlang-$k$ service | D. Gross, J. F. Shortle, J. M. Thompson, & C. M. Harris, *Fundamentals of Queueing Theory* (4th/5th ed., Wiley) | Tier 1 / Tier 2 | Ch. 2–4 ($M/M/c$ multiserver traffic intensity $\rho = \lambda/(c\mu)$, non-preemptive head-of-line priority queueing, Erlang-$k$ service time $\mathrm{Gamma}(k, \mu^{-1}/k)$) | Explicit `capacity` (beds) and `staff_count` ($c$ parallel treatment teams, $1 \le c \le \text{capacity}$); effective utilization $\rho_{\text{eff}} = \max(N_{\text{beds}}/\text{capacity}, N_{\text{demand}}/c)$; when $\rho_{\text{eff}} > \text{overwhelm\_threshold}$ (0.8), duration $\times 2.0$ and RTD probability $\times 0.5$; Erlang-$k$ via `rng.gamma(k, mean/k)` when $k > 1$ |

### 2.1 Quantitative Equations and Dimensional Checks

1. **Evacuation Transit Time (hours)**:
   Given Euclidean 3D ENU distance $d \ge 0$ (m), asset speed $v > 0$ (m/s), route condition $q \in (0, 1]$, and loading delay $L \ge 0$ (s):
   $$t_{\text{transit}} = \frac{L}{3600} + \frac{d}{3600 \cdot v \cdot q} \quad [\text{h}]$$

2. **Tick-Size-Invariant Pre-Treatment Deterioration Hazard**:
   For an untreated or waiting casualty wounded at logical hour $t_{\text{inj}}$ advancing across $[t_0, t_1]$ with $\tau_0 = \max(0, t_0 - t_{\text{inj}})$, $\tau_1 = \max(\tau_0, t_1 - t_{\text{inj}})$, Golden Hour threshold $G > 0$ (h), post-Golden-Hour multiplier $\alpha \ge 1$, base rate $\lambda_0(s) \ge 0$ ($\text{h}^{-1}$), and care modifier $m_{\text{care}} \in (0, 1]$:
   $$\Delta\tau_{\text{pre}} = \max(0, \min(\tau_1, G) - \tau_0), \qquad \Delta\tau_{\text{post}} = \max(0, \tau_1 - \max(\tau_0, G))$$
   $$\Lambda(t_0, t_1) = m_{\text{care}} \cdot \lambda_0(s) \cdot (\Delta\tau_{\text{pre}} + \alpha \cdot \Delta\tau_{\text{post}}), \qquad P_{\text{DOW}}(t_0, t_1) = -\mathrm{expm1}(-\Lambda(t_0, t_1))$$
   Because $\prod_i \exp(-\Lambda_i) = \exp(-\sum_i \Lambda_i)$, cumulative survival probability over any horizon is invariant to tick resolution.

3. **Treatment Duration Scaling (Era + Catalog Composition)**:
   To preserve `EraRuntimeContract` as the single authority for era-level treatment-duration overrides while respecting per-facility catalog times in `data/logistics/medical_facilities/*.yaml`:
   $$\mu_{\text{eff}}(f, s) = \mu_{\text{catalog}}(f, s) \cdot \frac{\mu_{\text{era}}(s)}{\mu_{\text{default}}(s)} \quad [\text{h}]$$
   When `runtime_owned=False` (legacy manual API), $\mu_{\text{eff}}(s) = \mu_{\text{era}}(s)$ directly.

---

## 3. Strict Typed Configuration and Preflight Contract

Configuration lives under `CampaignScenarioConfig.logistics.medical: MedicalLogisticsConfig` (`stochastic_warfare/logistics/config.py`). All models use `ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)` and strict non-boolean numeric/integer/bool validation.

### 3.1 Models

- `MedicalLogisticsConfig`:
  - `enabled: bool = False`
  - `triage_policy: Literal["STANDARD_NATO", "REVERSE_MASS_CASUALTY"] = "STANDARD_NATO"`
  - `facilities: list[MedicalFacilityConfig] = []`
  - `evacuation_assets: list[EvacuationAssetConfig] = []`
  - `evacuation_routes: list[EvacuationRouteConfig] = []`
  - `class_viii_consumption: ClassVIIIConsumptionProfileConfig = ClassVIIIConsumptionProfileConfig()`
  - Sourced mortality/queueing parameters (`golden_hour_hours`, `prehospital_dow_rate_*_per_hour`, `post_golden_hour_hazard_multiplier`, `organic_medic_hazard_multiplier`, `holding_stabilization_multiplier`, `role1_non_surgical_rtd_multiplier`, `role1_non_surgical_dow_probability`, `overwhelm_threshold`, `overwhelm_time_multiplier`, `overwhelm_rtd_penalty`, `rtd_probability_*`, `dow_probability_*_treated`, `erlang_shape_k`, `triage_time_hours`).
  - Intentionally excludes `treatment_hours_minor/serious/critical` so `EraRuntimeContract` remains the sole duration-override authority.
- `MedicalFacilityConfig`: `facility_id`, `side`, `facility_type` (`AID_STATION | FIELD_HOSPITAL | REAR_HOSPITAL`), `position` (2D/3D finite ENU), `capacity` (optional positive int; defaults to catalog `default_capacity`), `staff_count` (positive int $\le$ resolved capacity), `supply_depot_id`, `condition` $\in [0, 1]$.
- `EvacuationAssetConfig`: `asset_id`, `side`, `mode` (`GROUND_AMBULANCE | AIR_MEDEVAC | LITTER_CARRY`), `speed_mps > 0`, `patient_capacity >= 1`, `loading_delay_seconds >= 0`, `max_range_m` (optional `> 0`).
- `EvacuationRouteConfig`: `route_id`, `side`, `asset_id`, `from_facility_id` (`None` = Point of Injury), `to_facility_id`, `unit_types` (optional non-empty unique list, valid only when `from_facility_id is None`), `condition` $\in [0, 1]$.
- `ClassVIIIConsumptionProfileConfig`: `minor`, `serious`, `critical`, `stabilization` mappings of `item_id -> positive finite float`.

### 3.2 Fail-Closed Preflight (`ScenarioLoader._validate_medical_topology`)

Executed **before** unit construction, engine creation, or any `ModuleId.LOGISTICS` / `ModuleId.ENTITIES` RNG draw:
1. Misplaced root keys (`medical`, `medical_config`, `medical_facilities`) fail validation immediately.
2. `logistics.medical.enabled == True` requires `logistics.enabled == True`, at least one facility, at least one evacuation asset, and at least one Point-of-Injury evacuation route.
3. Every `facility_type` resolves in `MedicalFacilityLoader` (`data/logistics/medical_facilities/*.yaml`).
4. Every facility `position` lies inside terrain bounds `[0, width_m] x [0, height_m]`.
5. Every facility satisfies `1 <= staff_count <= effective_capacity`.
6. Every `supply_depot_id` references a declared `DepotConfig` on the exact same side.
7. Every route's `asset_id`, `to_facility_id`, and optional `from_facility_id` belong to the exact same side; inter-echelon routes strictly ascend in role (`from.facility_type < to.facility_type`) and obey `asset.max_range_m` when set; POI route `unit_types` reference declared initial/reinforcement unit types on that side.
8. `AIR_MEDEVAC` assets are rejected in pre-helicopter eras (`ancient_medieval`, `napoleonic`, `ww1`, `ww2`).
9. Every Class VIII item in `class_viii_consumption` exists in `SupplyItemLoader` with `supply_class == "CLASS_VIII"`.

---

## 4. Production Lifecycle & Single-Commit Casualty Accounting

### 4.1 Battle Casualty Intake (`battle_engagement_executor.py`)

When `ctx.medical_engine is not None and ctx.medical_engine.runtime_owned`:
- On a direct-fire hit with `result.damage_result.damage_fraction > 0` (and on aggregate volley/archery hits with positive casualty counts):
  - `MedicalEngine.commit_battle_casualties(...)` selects victims exclusively from currently present, effective crew (`member.is_effective() and not medical_engine.is_member_in_care(member.member_id)`).
  - If `damage_result.casualties` is populated (armored behind-armor effects), maps exact `CasualtyResult` entries deduplicated by `member_id`. If `damage_result.ammo_cookoff` is True, marks remaining present crew `KIA`.
  - If `damage_result.casualties` is empty (soft-target kinetic or blast/frag damage), selects junior-first victims proportional to `damage_fraction` and samples KIA vs WIA severities (`CRITICAL`, `SERIOUS_WOUND`, `MINOR_WOUND`) on `ModuleId.LOGISTICS` RNG.
  - Commits `PersonnelManager.apply_casualty(unit.personnel, member.member_id, injury)` and publishes `PersonnelCasualtyEvent` once per victim.
  - `KIA` casualties terminate immediately in `Unit.personnel` and are **never** admitted to `MedicalEngine`.
  - WIA casualties (`MINOR_WOUND`, `SERIOUS_WOUND`, `CRITICAL`) are admitted **exactly once** into `MedicalEngine` keyed by canonical unit-scoped identity `f"{unit_id}::{member_id}"` (since unit crew rosters use unit-local `crew-0000` IDs) and immediately dispatched onto the optimal reachable evacuation route from `unit.position`.
  - A member already in active medical care or permanently lost/KIA cannot be re-admitted; an `RTD` soldier who returns to duty and is later wounded again archives the completed episode before starting a new episode (`episode + 1`).

### 4.2 Logical-Time Progression (`SimulationEngine` -> `MedicalEngine.update`)

Each tick (`dt_hours = dt / 3600.0`, logical `timestamp = ctx.clock.current_time`), in deterministic sorted order:
1. Advance `_sim_time += dt_hours`.
2. **Pre-treatment deterioration**: apply piecewise Golden Hour hazard to active casualties not yet `IN_TREATMENT`; casualties dying before treatment release their evacuation slot or facility bed, commit `member.injury = InjuryState.KIA` on `Unit.personnel`, set `outcome = "DIED_OF_WOUNDS"`, and publish `CasualtyDiedOfWoundsEvent`.
3. **Evacuation arrivals**: casualties with `status == "EVACUATING"` and `_sim_time >= evacuation_arrival_time` release their asset slot and admit to destination facility (`CasualtyAdmittedEvent`) if operational with free bed capacity; otherwise divert to another reachable operational facility with free beds, or enter `AWAITING_BED` (`MedicalCapacityOverflowEvent`).
4. **Evacuation dispatch**: `AWAITING_EVACUATION` casualties (in triage priority order) board available evacuation assets (`CasualtyEvacuatedEvent`) or record `MedicalEvacuationFailedEvent` if no operational route exists.
5. **Bed admission & triage**: `AWAITING_BED` casualties admit when beds free up; `AWAITING_TRIAGE` casualties complete triage at `_sim_time >= triage_ready_time`. Role 1 (`AID_STATION`) casualties with `severity >= 2` that have an operational onward route to Role 2/3 consume stabilization Class VIII (if stocked), release their Role 1 bed, and enter onward evacuation to Role 2/3.
6. **Treatment start ($M/M/c$ staff + atomic Class VIII)**: `AWAITING_TREATMENT` and `AWAITING_SUPPLIES` casualties are evaluated in triage-policy order (`STANDARD_NATO` or `REVERSE_MASS_CASUALTY` when overwhelmed). When an active staff slot is free (`active_in_treatment < facility.staff_count`), `StockpileManager.consume_depot_class_viii()` attempts atomic debit of all required Class VIII items from `facility.supply_depot_id`:
   - On success: exact Class VIII quantities are debited (emitting `SupplyDepletedEvent` if depot Class VIII hits 0), `status` becomes `"IN_TREATMENT"`, and `estimated_completion` is set using era/catalog scaled duration, Erlang-$k$, and overwhelm multiplier.
   - On shortfall (or destroyed/captured depot): zero partial debit occurs, `status` becomes `"AWAITING_SUPPLIES"`, and `MedicalSupplyShortageEvent` is published once per shortage episode.
7. **Treatment completion**: `IN_TREATMENT` casualties with `_sim_time >= estimated_completion` resolve `RTD`, `DIED_OF_WOUNDS`, or `PERMANENT_LOSS` on `ModuleId.LOGISTICS` RNG. Following Wave 0 (`5af1c31`), facility capacity and authoritative `Unit.personnel` state (`KIA` on DOW; `MINOR_WOUND` for serious/critical RTD or `HEALTHY` for minor RTD on non-destroyed units) commit **before** publishing `ReturnToDutyEvent` / `CasualtyDiedOfWoundsEvent` / `CasualtyTreatedEvent`. `_handle_return_to_duty` in `engine.py` remains idempotent and refuses to restore crew on `UnitStatus.DESTROYED` units.

---

## 5. Persistence, Checkpoint Atomicity, and Exposure

- **Checkpoint version**: remains `119` (`_CHECKPOINT_VERSION` untouched).
- **Owner classification**: `medical_engine` is upgraded in `context_checkpoint.py` from `LEGACY_CLONE` to `TYPED_ATOMIC`.
- **Atomic staging & commit**: `MedicalEngine.stage_state()` / `commit_state()` validate schema version, `runtime_owned` parity, SHA-256 `configuration_fingerprint`, elapsed time alignment, facility/asset/route topology, exact occupancy conservation (`current_patients == active admitted count`, `active_in_treatment <= staff_count`, `in_transit_patients == active evacuating count`), Class VIII depot existence/ownership/catalog validity, chronology bounds, and cross-owner split-brain checks against live `Unit.personnel` injury states (`active -> InjuryState(severity)`, `DIED_OF_WOUNDS -> KIA`, `RTD -> effective on non-destroyed unit`, `PERMANENT_LOSS -> non-healthy`). Any tamper or split-brain payload raises `ValueError` before mutating any runtime owner.
- **Aggregation coherence**: `medical_engine` remains in `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` in `aggregation_state.py`, failing closed whenever `runtime_owned=True` or any facility/casualty/evacuation state is populated.
- **Events & API exposure**: All medical events (`CasualtyAdmittedEvent`, `CasualtyEvacuatedEvent`, `CasualtyTreatedEvent`, `ReturnToDutyEvent`, `CasualtyDiedOfWoundsEvent`, `MedicalSupplyShortageEvent`, `MedicalCapacityOverflowEvent`, `MedicalEvacuationFailedEvent`) are frozen `Event` dataclasses with JSON-native scalar fields and `source=ModuleId.LOGISTICS`, automatically recorded by `SimulationRecorder` and exposed through `GET /api/runs/{id}/events`.

---

## 6. Verification Plan & Non-Goals

### Verification Plan
1. **Unit tests** (`tests/unit/logistics/test_medical.py` + `tests/unit/logistics/test_medical_lifecycle.py`): config validation/rejection, Class VIII stockpile atomic debit/shortfall, Golden Hour tick-size invariance, triage policies (`STANDARD_NATO` vs `REVERSE_MASS_CASUALTY`), $M/M/c$ staff queueing & overwhelm, multi-echelon Role 1 $\to$ Role 2 evacuation, and Wave 0 release-before-event preservation.
2. **Production integration tests** (`tests/integration/logistics/test_medical_lifecycle.py`): `SimulationRuntimeFactory` / `SimulationEngine` enabled vs disabled controls, stocked Role 1/2 vs depleted Class VIII vs overwhelmed bed/staff capacity proving exact Class VIII consumption and observable `Unit.personnel` effective strength & RTD vs DOW outcome deltas, multi-hit no-double-counting proof, exact `ModuleId.LOGISTICS` RNG isolation, and FastAPI `GET /api/runs/{id}/events` exposure.
3. **Checkpoint & determinism tests** (`tests/integration/checkpoint/test_medical_continuation.py`): fresh & in-place v119 byte continuation across evacuation/triage/treatment/RTD/DOW, cross-process `PYTHONHASHSEED` invariance, 15+ atomic tamper/split-brain rollback cases, and aggregation fail-closed rejection.
4. **Data, docs, & regression gates**: `validate_scenario_data.py` (all 52 scenarios), `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, `ruff check`, and `evaluate_scenarios.py` confirming default shipped scenarios remain unchanged.

### Non-Goals
- Shipped scenario YAMLs retain default `logistics.medical.enabled = False` (preserving baseline shipped scenario behavior unchanged).
- Combat interdiction/destruction of in-transit MEDEVAC vehicles, blood cold-chain spoilage integration inside facilities, and theater-to-CONUS Role 4 strategic airlift scheduling remain out of scope for Phase 125.
