# Surrender and POW Lifecycle Integrity Contract

## Status

Living specification for Phase 120 (`REM-033`), building on:

- Phase 113 / `REM-019` (`docs/specs/morale-state-ownership.md` — single authoritative `MoraleRuntime`, immutable `MoraleStateRecord`, `Unit.status` & `RoutEngine` coherence, explicit rejection of the former `RoutEngine.process_surrender()` bypass)
- `REM-008` / `REM-009` / `REM-020` / `REM-021` (typed logistics runtime, Class I catalog-backed demand, and depot resupply authority)
- `REM-016` (strict aggregation owner classification and fail-closed uncoordinated state rejection)
- `docs/specs/checkpoint-state.md` (v119 `TYPED_ATOMIC` context checkpoint owners)

## Purpose and Scope

This contract defines one authoritative, atomic surrender-to-prisoner-of-war (POW) transaction and a runtime-owned POW sustainment, guarding, escape, transfer, evacuation, and release lifecycle across the production path:

`CampaignScenarioConfig -> ScenarioLoader -> SimulationContext (MoraleRuntime + PrisonerEngine on LOGISTICS RNG + StockpileManager / LogisticsRuntime) -> BattleManager._execute_morale (provenance-backed captor resolution & atomic surrender transaction) -> SimulationEngine (per-interval POW lifecycle, Class I consumption, guard fatigue, escape hazard, reachable-depot evacuation) -> SimulationRecorder / API -> v119 TYPED_ATOMIC checkpoint`

It replaces the rejected `RoutEngine.process_surrender()` bypass with one typed transaction that commits authoritative morale, unit status, active route removal, personnel disposition, real captor provenance, and `PrisonerEngine` intake together — never fabricating a captor from an arbitrary opposing side and never publishing phantom events when commit fails.

## Authoritative Military and Quantitative Basis

### Tier 1 Doctrinal Citations (`$research-military`)

| Modeling Decision | Contract Rule | Authoritative Source | Tier & Evidence Type | Applicability and Limits |
|---|---|---|---|---|
| Physical custody & captor provenance | A `ROUTED` unit may surrender into POW custody **only** when a real, active, opposing-side, capture-capable unit is within `capture_radius_m = 2000.0 m` (2D ENU distance, tie-broken lexicographically by `entity_id`). Airborne aircraft and submerged submarines cannot physically take surface prisoners. If no eligible captor exists, surrender is rejected / blocked and the unit remains `ROUTED` with zero POWs fabricated. | **Geneva Convention (III) relative to the Treatment of Prisoners of War** (12 Aug 1949), Art. 4 (*fallen into the power of the enemy*) & Art. 19; **FM 3-63**, *Detainee Operations* (HQDA, Jan 2014 / May 2022), Ch. 2 (*Point of Capture — 5 Ss: Search, Silence, Segregate, Speed, Safeguard*) ([ihl-databases.icrc.org](https://ihl-databases.icrc.org/en/ihl-treaties/gciii-1949); [armypubs.army.mil](https://armypubs.army.mil/)) | Tier 1 (Treaty law & official U.S. Army doctrine) | Models tactical physical custody acceptance in ENU meters; operational-level strategic capitulation treaties remain out of scope. |
| Guard-to-prisoner ratio & combat strength deduction | Default `guard_ratio = 10` (1 guard per 10 active tactical prisoners: $g_{\text{req}} = \lceil N / r \rceil$ for $N > 0$, $0$ otherwise). Assigned guards $g_{\text{assigned}} = \min(n_{\text{eff}}, g_{\text{req}})$ are deducted from the holding unit's available combat strength (`available_combat = n_eff - g_assigned`, `guard_readiness_factor = available_combat / n_eff`) in battle force-ratio assessments and accrue guard-duty fatigue (`guard_fatigue_per_hour = 0.02 / hr`) on assigned crew members, reducing `CombatPowerCalculator` readiness and effectiveness. | **FM 3-63**, *Detainee Operations*, Ch. 2–4; **FM 3-19.40 / FM 19-40**, *Internment/Resettlement Operations* (HQDA); **ATP 3-39.10**, *Police Operations* (HQDA) ([armypubs.army.mil](https://armypubs.army.mil/)) | Tier 1 (Official U.S. Army doctrine) | General compliant EPW collection-point planning baseline (1:5 to 1:10 doctrinal range; default 1:10). High-risk escort teams (1:1 to 1:6) can be modeled by configuring a smaller `guard_ratio`. |
| Processing, holding, evacuation, transfer & release timings | Point-of-capture tagging/screening (`UNPROCESSED -> PROCESSING -> HELD`): `processing_time_hours = 2.0 h`. Tactical Detainee Collection Point (DCP) automatic rearward evacuation threshold (`HELD -> EVACUATED`): `evacuation_delay_hours = 12.0 h` (doctrinal 12–24 h DCP clearing target), executed automatically only when a real same-side operational rear depot is reachable over an intact supply route (`condition > 0`). Explicit `transfer_custody()` moves an active group to another active same-side unit; `release()` transitions `UNPROCESSED`/`PROCESSING`/`HELD`/`EVACUATED` to `RELEASED` (repatriation). | **FM 3-63**, Ch. 2–3 (rapid POC/DCP evacuation within 12–24 h to preserve combat power); **ATP 3-39.10**, *Police Operations*; **Geneva Convention III (1949)**, Art. 19 (*evacuated as soon as possible out of danger*) & Art. 118 (*release and repatriation*) | Tier 1 (Treaty law & official U.S. Army doctrine) | Automatic evacuation requires a real reachable same-side depot; severed LOCs leave the capturing unit encumbered until routes reopen or custody is transferred. |
| Class I ration & water consumption | Every prisoner in active tactical custody (`UNPROCESSED`, `PROCESSING`, `HELD`) demands catalog-backed Class I rations and water at parity with detaining troops: `ration_mre_per_prisoner_per_hour = 0.125` (`3 MRE/person/day`, `0.85 kg/MRE` = `0.10625 kg/hr`) and `water_liters_per_prisoner_per_hour = 0.2375` (`1.5 gal/day = 5.7 L/day` temperate; `hot_weather_water_multiplier = 2.0` at `temperature_c >= 35.0 C`). Debited directly from the holding unit's `StockpileManager` inventory (`ration_mre`, `water_potable`) before `LogisticsRuntime._resupply()`, triggering real shortages and depot resupply draw. | **Geneva Convention III (1949)**, Art. 26 (rations sufficient in quantity/quality/variety plus drinking water at parity with detaining forces); **ATP 4-41**, *Army Field Feeding and Class I Operations*; **ATP 4-90** App. C (`3 MRE/day`); **ATP 4-44** App. A (`5.7 L/day` temperate baseline, `2x` arid/hot; `1.75 gal/day` EPW/medical planning ceiling), aligned to `data/logistics/supply_items/class_i.yaml` and `ConsumptionConfig` | Tier 1 (Treaty law, U.S. Army logistics doctrine, & repository supply catalog) | Tracks exact Class I demand even when `logistics.enabled=False` without fabricating shortages; debits live inventory and records unmet shortfalls whenever the holding unit has a registered `StockpileManager` inventory. |

### Quantitative Stochastic Model (`$research-models`)

All POW stochastic draws occur exclusively on the injected `ModuleId.LOGISTICS` generator (`RNGManager.get_stream(ModuleId.LOGISTICS)`), preserving strict isolation from `ModuleId.MORALE` and `ModuleId.COMBAT`.

1. **Personnel Disposition & Evasion at Surrender**:
   - Let $L = |\{m \in \text{unit.personnel} : m.\text{injury} \neq \text{KIA}\}|$ be the surrendering unit's exact living personnel (ordered by `member_id`), and $d \in [0, R_{\text{cap}}]$ be the 2D ENU distance to the capturing unit.
   - Evasion probability at capture scales linearly with capture distance:
     $$p_{\text{evade}} = \text{clip}\!\left(p_0 \cdot \frac{d}{R_{\text{cap}}},\; 0,\; 1\right)$$
     with default $p_0 = \text{initial\_escape\_base\_prob} = 0.15$ and $R_{\text{cap}} = 2000.0\,\text{m}$ (at $d = 0$, $p_{\text{evade}} = 0$ and zero RNG draws are consumed).
   - When $L > 0$ and $p_{\text{evade}} > 0$:
     $$k_{\text{evade}} \sim \text{Binomial}(L, p_{\text{evade}}) \quad \text{on } \texttt{ModuleId.LOGISTICS}$$
   - Captured personnel count $N_0 = L - k_{\text{evade}}$ satisfies exact conservation $N_0 + k_{\text{evade}} = L$. The first $N_0$ sorted living member IDs become `captured_member_ids` (held by the new `PrisonerGroup` if $N_0 > 0$) and the remaining $k_{\text{evade}}$ become `escaped_member_ids`.

2. **Continuous-Time In-Custody Escape Hazard (Tick-Rate Invariant)**:
   - Source: Competing-risk exponential thinning (S. M. Ross, *Introduction to Probability Models*, Tier 1 textbook) combined with FM 3-63 Ch. 2–4 & GC III Art. 91 escape drivers.
   - For an active tactical group with $N > 0$ held over effective elapsed step $\Delta t_h > 0$:
     - Guard coverage $c \in [0, 1]$: $c = 1.0$ if $g_{\text{req}} = 0$, $c = 0.0$ if the holding unit is not `ACTIVE`, otherwise $c = \min(1.0, g_{\text{assigned}} / g_{\text{req}})$.
     - Phase multiplier $m_{\text{phase}} = 1.5$ in `UNPROCESSED`/`PROCESSING`, $1.0$ in `HELD`.
     - Guard-deficit multiplier $m_{\text{guard}} = 1.0 + \beta_g (1 - c)$ with $\beta_g = 9.0$ ($1\times$ under full guard, $10\times$ when unguarded).
     - Ration/water shortfall multiplier $m_{\text{care}} = 1.0 + \beta_s f_{\text{shortfall}}$ with $\beta_s = 1.0$, where $f_{\text{shortfall}} \in [0, 1]$ is the mean unmet Class I ration/water demand fraction during the step.
     - Hourly escape hazard and step escape probability:
       $$\lambda_{\text{esc}} = \lambda_0 \cdot m_{\text{phase}} \cdot m_{\text{guard}} \cdot m_{\text{care}}, \qquad p_{\text{esc}}(\Delta t_h) = 1 - e^{-\lambda_{\text{esc}} \Delta t_h}$$
       with default $\lambda_0 = 0.002\,\text{hr}^{-1}$.
     - Escaped count in the step (only draws when $N > 0$, $\Delta t_h > 0$, and $p_{\text{esc}} > 0$):
       $$k_{\text{esc}} \sim \text{Binomial}(N, p_{\text{esc}}(\Delta t_h)) \quad \text{on } \texttt{ModuleId.LOGISTICS}$$
   - Exact conservation holds across every step and checkpoint:
     $$N_{\text{held}} + N_{\text{escaped\_in\_custody}} + N_{\text{released}} = N_0$$
   - When $N_{\text{held}}$ reaches $0$ through escapes, the group transitions to terminal status `ESCAPED`.

3. **Zero-RNG Neutrality**:
   - When no active tactical prisoner groups exist, `PrisonerEngine.update()` consumes zero `ModuleId.LOGISTICS` draws and mutates no unit inventory or fatigue. Existing scenarios without surrenders remain bit-for-bit unchanged.

## Requirements and Interfaces

### 1. Typed Atomic Surrender Transaction (`MoraleRuntime` + `PrisonerEngine`)

- `RoutEngine.process_surrender()` continues to reject unconditionally (`RuntimeError`) before any RNG, route, record, status, or event mutation.
- `MoraleTransitionCause.SURRENDER = "surrender"` joins `MoraleTransitionCause`.
- `MoraleRuntime` exposes owner-bound two-phase surrender methods:
  - `prepare_surrender(unit_id, *, capturing_unit_id, capturing_side, cause, timestamp, current_time_s) -> MoraleSurrenderPlan`
  - `commit_surrender(plan) -> MoraleStateChangeEvent`
  - `rollback_surrender(plan) -> None`
- `MoraleRuntime.check_transition(..., allow_surrender: bool = False)` does **not** commit an un-captured `ROUTED -> SURRENDERED` transition by default; when `allow_surrender=False`, a `SURRENDERED` Markov draw clamps to `ROUTED` so no production path can fabricate a captorless surrender.
- `PrisonerEngine.execute_surrender(...) -> SurrenderTransactionResult` executes the ONE authoritative surrender transaction:
  1. Validates `surrendering_unit`, `capturing_unit`, `morale_runtime`, `timestamp`, `current_time_s`, capture capability, proximity (`distance_m <= capture_radius_m`), active captor status (`UnitStatus.ACTIVE`), opposing sides, non-inactive surrendering unit (`ROUTED`/`ROUTING`), and non-duplicate surrender (`unit_id not in self._surrender_records`).
  2. Snapshots `MORALE` RNG (if caller passed pre-check RNG state) and `LOGISTICS` RNG (`self._rng`).
  3. Stages `MoraleSurrenderPlan` and `_SurrenderIntakePlan` (computing exact living personnel and deterministic capture-evasion draw on `ModuleId.LOGISTICS`).
  4. Commits `MoraleRuntime.commit_surrender(morale_plan)` and `PrisonerEngine._commit_surrender_intake(intake_plan)` atomically.
  5. If ANY error occurs before the first event is published, rolls back `PrisonerEngine`, rolls back `MoraleRuntime` (record, `Unit.status`, `Unit.speed`, active rout), rewinds both RNG streams (`MORALE` and `LOGISTICS`), and publishes **zero** events.
  6. ONLY AFTER both commits succeed, publishes the ordered event batch via `EventBus.publish_collecting`:
     1. `MoraleStateChangeEvent` (`old_state=ROUTED`, `new_state=SURRENDERED`, exact `logical_time_s`)
     2. `SurrenderEvent` (`unit_id`, `capturing_side`, `capturing_unit_id`, `personnel_surrendered`, `personnel_escaped`, `prisoner_group_id`, `logical_time_s`)
     3. `PrisonerCapturedEvent` (when `personnel_surrendered > 0`, carrying `capturing_unit_id`, `prisoner_count`, `side_captured`, `group_id`, `surrendering_unit_id`, `capturing_side`, `escaped_at_capture`)
     Any subscriber failure is surfaced as an `ExceptionGroup` (never swallowed), while state was already atomically committed before notification.

### 2. Battle & Engine Production Wiring

- `ScenarioLoader._create_engines()` constructs a runtime-owned `PrisonerEngine(bus, logistics_rng, config=PrisonerConfig(), runtime_owned=True)` on `ModuleId.LOGISTICS` and injects it into `SimulationContext.prisoner_engine`.
- `BattleManager._execute_morale()` selects the nearest active capture-capable opposing unit within `capture_radius_m` (tie-broken by `entity_id`):
  - If a `ROUTED` unit has an eligible captor and rolls `SURRENDERED` on `MORALE` RNG, it commits through `PrisonerEngine.execute_surrender(...)` with full rollback coverage for both `MORALE` and `LOGISTICS` RNG streams.
  - If no eligible captor exists within `capture_radius_m`, `allow_surrender=False` prevents captorless surrender and fabricates zero POWs.
  - Active holding units contribute their `guard_readiness_factor(unit)` (rather than full `1.0`) to battle morale force ratios.
- `SimulationEngine._step_interval()` invokes `ctx.prisoner_engine.update(...)` once per logical tick across all resolutions (`STRATEGIC`, `OPERATIONAL`, `TACTICAL`) immediately prior to `logistics_runtime.update(...)`, using `effective_dt_s = min(dt, max(0.0, elapsed_s - group.captured_time_s))` so newly captured groups are not charged for the tick of capture while existing groups advance processing/holding timers, debit Class I `ration_mre` + `water_potable` from `StockpileManager`, accrue guard fatigue, roll deterministic escapes on `ModuleId.LOGISTICS`, and auto-evacuate to reachable same-side rear depots when `holding_elapsed_hours >= evacuation_delay_hours`.

### 3. State, Checkpoint (`_CHECKPOINT_VERSION == 119`), and Aggregation

- `_CHECKPOINT_VERSION` remains `119`.
- `prisoner_engine` is registered in `_CONTEXT_STATE_ENGINE_NAMES` and `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (`TYPED_ATOMIC` via `get_state` / `stage_state` / `commit_state` / `set_state`) with `schema_version = 2` and no RNG mirror.
- `SimulationContext` validates `prisoner_engine.rng is rng_manager.get_stream(ModuleId.LOGISTICS)` and cross-validates `prisoner_engine` live bindings on capture and staged bindings on restore before any mutation:
  - Every `surrender_record` cross-validates against `units_by_side` and `MoraleRuntime` (`SURRENDERED` state, compatible status, exact `last_transition_time_s == surrender_time_s`, valid opposing captor unit/side, valid personnel counts and member IDs, `surrender_time_s <= elapsed_s`). Pre-existing/externally forced `SURRENDERED` targets with no `surrender_record` (e.g., authored initial state or indirect-fire TOT regression fixtures) remain admissible, while every runtime-owned `PrisonerGroup` must link to a valid `surrender_record`.
  - Every `PrisonerGroup` cross-validates exact personnel conservation (`count + escaped_in_custody + released_count == initial_count`), status invariants, holder unit/side existence, `surrender_record` link when `runtime_owned=True`, and Class I accounting bounds.
  - Versionless legacy checkpoints lacking `"prisoner_engine"` synthesize empty prisoner state only if no checkpoint unit is `SURRENDERED`; versioned checkpoints require `"prisoner_engine"` when the context has a `PrisonerEngine` owner.
- `aggregation_state.py` classifies `"prisoner_engine"` in `EMPTY_ONLY_AGGREGATION_OWNER_NAMES` (checking `"groups"` and `"surrender_records"`): empty prisoner state allows aggregation cleanly; populated prisoner/surrender state fails closed atomically.

### 4. Recorder and API Exposure

- `SimulationRecorder` automatically records all surrender and POW lifecycle events (`MoraleStateChangeEvent`, `SurrenderEvent`, `PrisonerCapturedEvent`, `PrisonerTransferredEvent`, `PrisonerEscapedEvent`, `PrisonerReleasedEvent`, `PrisonerSupplyShortfallEvent`) with authoritative logical timestamps and JSON-native scalar payloads.
- `api/run_manager.py` preserves the exact 4-key `summary["sides"]` contract (`total`, `active`, `disabled`, `destroyed`) and exposes `summary["prisoners"] = prisoner_engine.summary()` (including `total_surrendered_units`, `surrendered_units_by_side`, `total_captured`, `active_held`, `evacuated`, `escaped_at_capture`, `escaped_in_custody`, `released`, `guards_required`, cumulative Class I demand/consumption/shortfall, `surrender_records`, and `groups`) in run results (`GET /api/runs/{id}`).
- `api/routers/runs.py` filters `GET /api/runs/{id}/events` by `capturing_side` and `side_captured` in addition to `side` and `attacker_side`.

## Production Trace (Completion Evidence Matrix)

| Stage | Applicability | Proof Obligation |
|---|---|---|
| Declared | Yes | Strict `PrisonerConfig`, `PrisonerStatus`, `SurrenderRecord`, `PrisonerGroup`, `MoraleSurrenderPlan`, `_SurrenderIntakePlan`, `SurrenderTransactionResult`, `PrisonerRestorePlan`, enriched `SurrenderEvent`, and typed POW events (`PrisonerCapturedEvent`, `PrisonerTransferredEvent`, `PrisonerEscapedEvent`, `PrisonerReleasedEvent`, `PrisonerSupplyShortfallEvent`). |
| Loaded | Yes | `ScenarioLoader._create_engines()` constructs runtime-owned `PrisonerEngine` on `ModuleId.LOGISTICS` and binds it onto `SimulationContext.prisoner_engine`. |
| Wired | Yes | `BattleManager._execute_morale()` routes eligible surrenders through `PrisonerEngine.execute_surrender()` and deducts guard readiness from force ratio; `SimulationEngine._step_interval()` ticks `PrisonerEngine.update()` into `StockpileManager` / `LogisticsRuntime`; `context_checkpoint.py`, `runtime_context.py`, `aggregation_state.py`, and `api/` wire persistence and exposure. |
| Enabled | N/A | Surrender integrity is not a feature-flag toggle: every accepted surrender must execute through the authoritative transaction (`REM-033`). |
| Exercised | Yes | Seeded production `SimulationRuntimeFactory` / `SimulationEngine` runs exercise surrender -> POW group creation -> Class I ration/water draw & depot resupply -> guard fatigue & readiness deduction -> in-custody escape -> custody transfer -> reachable-depot evacuation -> release, plus no-captor, inactive-unit, duplicate-processing, and commit/subscriber failure controls. |
| Outcome-affecting | Yes | Controlled production comparison proves holding POWs measurably drains captor Class I rations/water, increases depot Class I draw, degrades captor combat readiness/effective power while guarding, and restores readiness once POWs are evacuated/transferred/released; unguarded or ration-starved POWs escape at higher rates; severed supply routes prevent automatic evacuation. |
| Persisted/exposed | Yes | v119 `TYPED_ATOMIC` fresh & in-place byte-identical continuation across active POW custody/escape/evacuation, split-brain tamper rejection matrix against `MoraleRuntime` and unit roster, `PYTHONHASHSEED` replay invariance, `SimulationRecorder` exact event stream, and FastAPI `/api/runs/{id}` + `/api/runs/{id}/events` + `/api/runs/{id}/forces` exposure. |

## Non-Goals

- Does not bump `_CHECKPOINT_VERSION` beyond `119`.
- Does not add a feature toggle to disable surrender integrity (`E = N/A`).
- Does not modify `CombatPowerCalculator`, `BattleEngagementExecutor`, `BattleMovementExecutor`, `MaintenanceEngine`, `MedicalEngine`, or `data/` YAML catalogs.
- Does not model strategic theater-level POW camp construction, prisoner-exchange diplomatic treaties, or escaped-POW re-formation into new combat units (escaped personnel are explicitly accounted as escaped from custody and removed from captor holding).
