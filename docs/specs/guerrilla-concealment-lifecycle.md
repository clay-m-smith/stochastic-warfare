# Guerrilla Concealment State Integrity Specification (Phase 119 / REM-032)

## 1. Purpose and Scope

This specification defines the production contract for **Phase 119 / REM-032 (Guerrilla Concealment State Integrity)**.
It replaces the retired Phase 68 populated-area `blend_probability -> UnitStatus.ROUTING` proxy and the Phase 113 `UnsupportedGuerrillaBlendError` fail-closed guard with a typed, deterministic, non-morale concealment and disengagement lifecycle owner:

1. **Authoritative Production Population Boundary**: Strict typed scenario population configuration (`CampaignScenarioConfig.population: PopulationScenarioConfig`) loaded into `SimulationContext.population_manager` as an exact `PopulationManager` (`stochastic_warfare/terrain/population.py`), exposing `density_at(pos)`, `disposition_at(pos)`, `region_at(pos)`, and `query_at(pos)`. Removes the broken `population_engine` / `get_density_at()` lookup and stops silently substituting a `CivilianManager` lacking `density_at()` on `SimulationContext.population_manager`. Invalid or missing population configurations fail closed at load time rather than fabricating density.
2. **Typed Non-Morale Concealment State Owner**: `GuerrillaConcealmentManager` (`stochastic_warfare/combat/concealment.py`), owned by `UnconventionalWarfareEngine` (`stochastic_warfare/combat/unconventional.py`), managing explicit typed per-unit lifecycle states (`ACTIVE`, `CONCEALED`, `RE_EMERGED`, `DISCOVERED`, `DISPERSED`) without mutating `MoraleRuntime`, writing `UnitStatus.ROUTING`, or silently deleting units from `units_by_side`.
3. **End-to-End Production Wiring**:
   - **Disengage & blend**: `battle_engagement_executor.py` evaluates guerrilla disengagement against `ctx.population_manager` and delegates blend rolls to `UnconventionalWarfareEngine.attempt_guerrilla_blend(...)`.
   - **Detection & Fog of War**: `fog_of_war.py` and `battle.py` suppress conventional sensor acquisition of concealed/dispersed units and immediately sever pre-existing contacts, fusion tracks, and observer track supports inside the transactional FOW update while preserving Phase 131 covariance, Phase 133 deception, and Phase 138 scan-history invariants.
   - **Targetability, Active Enemies & Movement**: `battle.py`, `battle_movement_executor.py`, `battle_engagement_executor.py`, and `campaign.py` exclude `CONCEALED` and `DISPERSED` units from active-enemy sets, targeting solutions (preserving Phase 130's closed 36-member `TargetingDisposition` partition), overt movement, and engagement initiation while keeping `MoraleRuntime` and `_execute_morale` completely untouched.
   - **Logical-Time Lifecycle Progression**: `SimulationEngine._step_interval` (step `5d`, after step `5c` and before victory evaluation, avoiding step `5a-pre` reserved for REM-033) advances concealment timers, counter-insurgency (COIN) population-screening discovery hazards, reconstitution re-emergence, and terminal dispersal across all tick resolutions (`STRATEGIC`, `OPERATIONAL`, `TACTICAL`).
   - **Victory, Roster, Recorder & API Exposure**: `victory.py` explicitly separates overt active forces, concealed covert forces, and terminals (`DISPERSED`, `DESTROYED`, `SURRENDERED`, `DISABLED`, `ROUTING`) across objective control, `force_destroyed`, `morale_collapsed`, and `evaluate_force_advantage`. All concealment lifecycle events flow through `EventBus` -> `SimulationRecorder` -> FastAPI `GET /api/runs/{id}/events`, and per-unit concealment state plus side concealed/dispersed counts are exposed in replay map frames and run summaries.
4. **Atomic v119 Checkpoint Persistence**: `unconventional_engine` and `population_manager` are registered as `TYPED_ATOMIC` owners inside checkpoint version `119` (`_CHECKPOINT_VERSION` unchanged), with full `stage_state()`/`commit_state()` cross-validation against the live roster, `MoraleRuntime` (proving concealed units are never falsely `ROUTED`), and `aggregation_state.py`.

When `unconventional.concealment.enabled` is `False` (the default for all 52 shipped scenarios), populated-area blending and concealment ticking are inactive, zero additional `COMBAT` or `POPULATION` RNG draws are consumed, and standard guerrilla tactical retreat behavior is preserved unchanged.

---

## 2. Authoritative Military Doctrine and Quantitative Model Basis

Every behavioral rule, state transition, and default parameter maps to traceable Tier 1 or Tier 2 military doctrine and operations-research sources:

| Mechanism | Authoritative Source | Tier | Section / Finding | Contract Mapping |
|---|---|---|---|---|
| Blending into population, anonymity, hit-and-run disengagement vs. morale collapse | U.S. Army & USMC **FM 3-24 / MCWP 3-33.5**, *Insurgencies and Countering Insurgencies* (May 2014) | Tier 1 | Ch. 4–5 & Ch. 7 (Insurgents avoid decisive overmatch, abandon overt combat posture to blend into local populace, exploit anonymity to break contact and reconstitute; disappearance is tactical concealment, not morale rout or destruction) | Non-morale `ConcealmentState` owner (`CONCEALED` keeps `UnitStatus.ACTIVE` and untouched `MoraleRuntime`); cedes overt objective control; breaks sensor contact without counting as destroyed or morale-collapsed |
| Population sanctuaries, reconstitution, Identity Intelligence & COIN screening | Joint Chiefs of Staff **JP 3-24**, *Counterinsurgency* (April 2018, validated 2021) | Tier 1 | Ch. II–III ("Wars amongst the people": insurgents use populated sanctuaries to rest/reconstitute; counterinsurgents require population screening and local intelligence to distinguish embedded combatants from civilians) | Reconstitution timer `[min_concealment_duration_s, max_concealment_duration_s]` with cordon clearance check (`re_emergence_safe_enemy_distance_m`); COIN close-cordon screening discovery inside `screening_radius_m` |
| Populated-area density thresholds (rural vs. town cluster vs. urban core) | **UN Statistical Commission (March 2020)**, *Degree of Urbanisation* (Level 1 international standard) | Tier 1 | Level 1 grid-cell standard: rural $< 300\text{ people/km}^2$; semi-dense towns/urban clusters $\ge 300\text{ people/km}^2$; dense cities/urban cores $\ge 1500\text{ people/km}^2$ | `min_population_density_per_km2 = 300.0`, `saturation_population_density_per_km2 = 1500.0`; density below `300.0` yields $P_{\text{blend}} = 0.0$ (standard physical retreat, zero COMBAT draw) |
| Local population disposition effects on concealment and denunciation | D. Galula, *Counterinsurgency Warfare: Theory and Practice* (1964, Praeger); C. Paul, C. P. Clarke, B. Grill, & M. Dunigan, *Paths to Victory: Lessons from Modern Insurgencies* (RAND MG-1111-1-OSD, 2013) | Tier 1 / Tier 2 | Galula Ch. 1 & 5 (population support is decisive; sympathetic populace shields cells while pro-government populace exposes them); RAND (71 insurgencies): population density & support strongly condition sanctuary survival and COIN screening efficacy | Disposition multipliers on blend probability (`FRIENDLY=0.70`, `NEUTRAL=1.00`, `HOSTILE=1.15` relative to COIN force, or `sympathetic_side`-aware when declared) and COIN screening discovery hazard (`FRIENDLY=1.50`, `NEUTRAL=1.00`, `HOSTILE=0.50`) |
| COIN security-force density ratio for population control/screening | J. T. Quinlivan, *"Force Requirements in Stability Operations"*, *Parameters* 25(4):59–69 (Winter 1995–96; RAND) & FM 3-24 (2006 §1-67 / 2014) | Tier 1 / Tier 2 | Empirical stability-operations benchmark of **20 security personnel per 1,000 residents** ($r_{\text{ref}} = 20.0$) for effective population control and screening (Malaya, Northern Ireland) | Screening effort $E_{\text{screen}} = (1000 \cdot N_{\text{sec}} / N_{\text{pop}}) / r_{\text{ref}}$ normalized against `screening_force_density_reference_per_1000 = 20.0` |
| Continuous-time tick-size-invariant random search discovery hazard | B. O. Koopman, *Search and Screening* (OEG Report 56, 1946 / Pergamon 1980); A. R. Washburn, *Search and Detection* (4th ed., INFORMS, 2002) | Tier 1 / Tier 2 | Random-search exponential detection law $P(\Delta t) = 1 - \exp(-\lambda \Delta t)$ where instantaneous hazard $\lambda$ scales with search effort per unit target area/population | Tick-size-invariant COIN screening discovery probability $P_{\text{disc}}(\Delta t) = -\operatorname{expm1}(-\lambda_{\text{disc}} \Delta t_{\text{h}})$ on `ModuleId.POPULATION` RNG stream |

### 2.1 Quantitative Equations and Dimensional Checks

1. **Populated-Area Blend Probability** (evaluated when `casualties_fraction > disengage_threshold`, `elapsed_s >= blend_cooldown_until_s`, and `concealment_cycles < max_concealment_cycles`):
   Let $\rho = \text{PopulationManager.density\_at}(x) \ge 0$ ($\text{people/km}^2$), $\rho_{\min} = \text{min\_population\_density\_per\_km2} > 0$, $\rho_{\text{sat}} = \text{saturation\_population\_density\_per\_km2} > \rho_{\min}$, base probability $p_0 \in [0, 1]$, and disposition blend multiplier $m_{\text{disp}} \ge 0$:
   - If $\rho < \rho_{\min}$ or $p_0 = 0$:
     $$P_{\text{blend}} = 0.0 \quad (\text{zero RNG draws consumed; unit executes physical retreat})$$
   - If $\rho \ge \rho_{\min}$ and $p_0 > 0$:
     $$f_\rho(\rho) = 0.5 + 0.5 \cdot \operatorname{clamp}\!\left(\frac{\rho - \rho_{\min}}{\rho_{\text{sat}} - \rho_{\min}},\, 0.0,\, 1.0\right) \in [0.5,\, 1.0]$$
     $$P_{\text{blend}} = \operatorname{clamp}\!\left(p_0 \cdot f_\rho(\rho) \cdot m_{\text{disp}},\, 0.0,\, 1.0\right)$$
   - Sample $u \sim \mathrm{Uniform}(0, 1)$ from `ModuleId.COMBAT`.
   - If $u < P_{\text{blend}}$:
     - Sample reconstitution duration $T_{\text{rec}} = T_{\min}$ if $T_{\min} = T_{\max}$, else $T_{\text{rec}} \sim \mathrm{Uniform}(T_{\min}, T_{\max})$ from `ModuleId.COMBAT` (units: seconds).
     - Commit `ConcealmentState.CONCEALED` with `re_emerge_due_time_s = elapsed_s + T_rec`, `unit.speed = 0.0`, and publish `GuerrillaConcealedEvent`.
   - Else ($u \ge P_{\text{blend}}$):
     - Increment `failed_blend_attempts`, set `blend_cooldown_until_s = elapsed_s + blend_retry_cooldown_s`, publish `GuerrillaBlendFailedEvent(reason="blend_roll_failed")`, and fall through to deterministic physical retreat.

2. **Counter-Insurgency Screening Discovery Hazard** (evaluated once per logical tick in `SimulationEngine` step `5d` for each `CONCEALED` unit in lexicographical `unit_id` order, skipping the entry tick `entered_time_s == elapsed_s`):
   Let $R_{\text{screen}} > 0$ (m) be `screening_radius_m`, giving screening zone area:
   $$A_{\text{km}^2} = \pi \left(\frac{R_{\text{screen}}}{1000.0}\right)^2 \quad [\text{km}^2]$$
   Let $\rho = \text{PopulationManager.density\_at}(x)$ ($\text{people/km}^2$), so local screened population is:
   $$N_{\text{pop}} = \max\!\left(1.0,\; \rho \cdot A_{\text{km}^2}\right) \quad [\text{residents}]$$
   Let $N_{\text{sec}} \ge 0$ be the total effective personnel of overt active opposing `GROUND` / `AMPHIBIOUS` units within Euclidean 2D distance $\le R_{\text{screen}}$ of the concealed unit.
   - If $N_{\text{sec}} = 0$ or $\lambda_0 = 0$: no screening draw occurs (`ModuleId.POPULATION` untouched).
   - If $N_{\text{sec}} > 0$ and $\lambda_0 > 0$:
     $$r_{\text{sec}} = 1000.0 \cdot \frac{N_{\text{sec}}}{N_{\text{pop}}} \quad \left[\frac{\text{personnel}}{1000\text{ residents}}\right], \qquad E_{\text{screen}} = \frac{r_{\text{sec}}}{r_{\text{ref}}} \quad [\text{dimensionless}]$$
     $$\lambda_{\text{disc}} = \lambda_0 \cdot E_{\text{screen}} \cdot m_{\text{screen}}(d) \quad [\text{h}^{-1}]$$
     $$P_{\text{disc}}(\Delta t) = -\operatorname{expm1}\!\left(-\lambda_{\text{disc}} \cdot \frac{\Delta t}{3600.0}\right) \in [0, 1)$$
     - **Tick-size invariance**: For any partition $\sum_i \Delta t_i = \Delta T$ with constant screening posture, $\prod_i (1 - P_{\text{disc}}(\Delta t_i)) = \exp(-\lambda_{\text{disc}} \Delta T / 3600)$ identically across `STRATEGIC`, `OPERATIONAL`, and `TACTICAL` tick durations.
     - Sample $u \sim \mathrm{Uniform}(0, 1)$ from `ModuleId.POPULATION`.
     - If $u < P_{\text{disc}}(\Delta t)$: commit `ConcealmentState.DISCOVERED`, set `blend_cooldown_until_s = elapsed_s + discovery_blend_cooldown_s`, `discovery_exposure_until_s = elapsed_s + discovery_exposure_duration_s`, and publish `GuerrillaDiscoveredEvent`.

3. **Reconstitution Re-Emergence and Terminal Dispersal**:
   For a `CONCEALED` unit surviving screening on tick `elapsed_s > entered_time_s`:
   - If physical `unit.status` is no longer `UnitStatus.ACTIVE` (e.g., `DISABLED`, `DESTROYED`, `SURRENDERED` via area fire, CBRN, or scripted pulse): transition to `ConcealmentState.DISPERSED` (`last_cause="unit_incapacitated"`) and publish `GuerrillaDispersedEvent`.
   - Else if `elapsed_s >= re_emerge_due_time_s`:
     - Compute current unit casualty fraction $c \in [0, 1]$ from `unit.personnel` (or cumulative battle casualties if personnel list is empty).
     - If $c \ge \text{dispersal\_casualty\_threshold}$: commit terminal `ConcealmentState.DISPERSED` (`last_cause="catastrophic_dispersal"`, `unit.speed = 0.0`) and publish `GuerrillaDispersedEvent`.
     - Else if nearest overt active enemy distance $\ge \text{re\_emergence\_safe\_enemy\_distance\_m}$ **or** `elapsed_s - entered_time_s >= max_concealment_duration_s`: commit `ConcealmentState.RE_EMERGED` (`blend_cooldown_until_s = elapsed_s + re_emergence_blend_cooldown_s`, `last_cause="reconstituted_re_emergence"`) and publish `GuerrillaReEmergedEvent`.

---

## 3. Strict Typed Configuration and Fail-Closed Preflight

All new scenario configuration schemas use `ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)` and strict non-boolean numeric/int/bool validators.

### 3.1 `CampaignScenarioConfig.population: PopulationScenarioConfig | None = None`
- `cell_size_m: float | None = None` (finite `> 0`; defaults to `terrain.cell_size_m`)
- `base_density_per_km2: float = 0.0` (finite `>= 0`; defaults to `0.0` — never fabricated)
- `zones: list[PopulationZoneConfig] = []`:
  - `zone_id: str` (non-empty trimmed, unique)
  - `name: str = ""`
  - Exactly one geometry: circular (`center: tuple[float, float]`, `radius_m: float > 0`) **or** polygonal (`boundary: list[tuple[float, float]]` with $\ge 3$ vertices and positive area)
  - `density_per_km2: float >= 0` (finite)
  - `disposition: Literal["FRIENDLY", "NEUTRAL", "HOSTILE"] = "NEUTRAL"`
  - `sympathetic_side: str | None = None` (optional scenario side name; if set, must match a declared side in `CampaignScenarioConfig.sides`)

### 3.2 `CampaignScenarioConfig.unconventional: UnconventionalScenarioConfig`
- `concealment: GuerrillaConcealmentConfig` (`enabled: StrictBool = False` by default; `0 <= disengage_threshold <= 1`, `0 <= base_blend_probability <= 1`, `0 < min_population_density_per_km2 < saturation_population_density_per_km2`, `0 < min_concealment_duration_s <= max_concealment_duration_s`, `screening_radius_m > 0`, `screening_base_hazard_per_hour >= 0`, `screening_force_density_reference_per_1000 > 0`, `max_concealment_cycles >= 1`, `0 < dispersal_casualty_threshold <= 1`).

### 3.3 Fail-Closed Preflight (`ScenarioLoader._preflight_population_and_concealment`)
Executed **before** force construction or any `ENTITIES`/`COMBAT`/`POPULATION` RNG draw:
1. Misplaced root keys (`population_config`, `population_zones`, `guerrilla_concealment`, `concealment_config`) fail validation immediately.
2. Every declared population zone's center (or every polygon vertex) must lie inside terrain bounds `[0, terrain.width_m] x [0, terrain.height_m]`.
3. Every zone's optional `sympathetic_side` must name a declared scenario side.
4. `unconventional.concealment.enabled == True` requires:
   - `calibration_overrides.enable_unconventional_warfare is True`;
   - `config.population is not None` (never fabricates density when population layer is missing!).
5. When `config.population is not None`, `ScenarioLoader` constructs an exact `PopulationManager` via `PopulationManager.from_scenario_config(...)` and assigns it to `ctx.population_manager`. When `config.population is None`, `ctx.population_manager` remains `None` (it never assigns a `CivilianManager` lacking `density_at()`).
6. When `config.unconventional.concealment.enabled` is `True`, `ScenarioLoader` instantiates `UnconventionalWarfareEngine` with `config_concealment=config.unconventional.concealment` and injected `population_rng=rng_mgr.get_stream(ModuleId.POPULATION)` even when `escalation_config` is `None`.

---

## 4. Production Wiring Across Subsystems

| Boundary | Behavior for `CONCEALED` | Behavior for `DISPERSED` | Behavior for `RE_EMERGED` / `DISCOVERED` |
|---|---|---|---|
| `Unit.status` & `MoraleRuntime` | `UnitStatus.ACTIVE`; `MoraleRuntime` untouched (never `ROUTED`/`ROUTING`) | `UnitStatus.ACTIVE` (unless physically incapacitated); `MoraleRuntime` untouched | `UnitStatus.ACTIVE`; `MoraleRuntime` untouched |
| `fog_of_war.py` / `battle.py` FOW | Excluded from overt observers & conventional sensor targets; pre-existing contact, track, and observer track support immediately dropped inside transactional FOW update | Same as `CONCEALED` | Full overt observer & target; `DISCOVERED` receives `0.0` terrain concealment until `discovery_exposure_until_s` |
| `battle.py` targeting (`TacticalTargetingRuntime`) | Excluded from overt targets; concealed shooter gets empty `NO_TARGET`; mid-tick revalidation returns `NO_CONTACT` (preserves Phase 130 36-member partition) | Excluded from overt targets; dispersed shooter gets empty `NO_TARGET`; mid-tick revalidation returns `TARGET_INACTIVE` | Full Phase 130 availability-aware targeting |
| `battle.py` battles & active enemies | Excluded from `_build_enemy_data`, `detect_engagement`, LOD active count, and active battle sides; battle with only concealed survivors terminates as `"disengaged"` | Excluded from `_build_enemy_data`, `detect_engagement`, and active battle sides | Full battle participation |
| `battle_movement_executor.py` & `campaign.py` | Speed `0.0`; skipped in strategic movement; tactical movement observes `MovementReason.INACTIVE`; excluded from enemy movement centroids | Speed `0.0`; skipped in strategic & tactical movement (`MovementReason.INACTIVE`) | Full strategic & tactical movement |
| `victory.py` | Excluded from overt objective control; **not** counted as destroyed/surrendered or morale-collapsed; counted explicitly as concealed covert force in `summarize_forces` and `evaluate_force_advantage` (0.5 survival weight) | Excluded from overt objective control; counted as neutralized (`dispersed`) in `force_destroyed` and `0.0` survival weight in `evaluate_force_advantage`; **not** counted as morale-collapsed | Full overt active force accounting |
| `recorder.py` & `api/` | Frozen events recorded on `EventBus` and served via `GET /api/runs/{id}/events`; `MapUnitFrame.concealment_state` (`"cs"` in compact frame) and API side summary `"active"` / `"concealed"` / `"dispersed"` fields exposed (`SideForceAccounting.overt_active` on `VictoryEvaluator.summarize_forces`) | Same (`"dispersed"`) | Same (`"re_emerged"` / `"discovered"` / `"active"`) |

---

## 5. State, Determinism, and v119 Checkpoint Persistence

- **RNG Stream Ownership**:
  - `ModuleId.COMBAT`: guerrilla blend success roll and reconstitution duration draw.
  - `ModuleId.POPULATION`: COIN population-screening discovery draw.
  - Zero Python `random.*`, zero module-level `np.random`, zero wall-clock time.
- **Deterministic Ordering**: All unit scans, enemy screening counts, and serialized maps iterate in lexicographical `unit_id` / `obstacle_id` / `region_id` order.
- **Checkpoint Version**: Remains `119` (`_CHECKPOINT_VERSION == 119`).
- **Owner Dispositions (`context_checkpoint.py`)**:
  - `unconventional_engine`: upgraded from `LEGACY_CLONE` to `TYPED_ATOMIC`.
  - `population_manager`: registered in `_CONTEXT_STATE_ENGINE_NAMES` and `_TYPED_CONTEXT_CHECKPOINT_OWNER_NAMES` (`TYPED_ATOMIC`; omitted from checkpoint when `ctx.population_manager is None`, preserving 100% compatibility with all existing scenarios).
- **Atomic Cross-Validation (`UnconventionalWarfareEngine.stage_state`)**:
  Validates schema version, exact key topology, strict scalar types, `config_fingerprint` parity, `enabled` parity, IED state integrity, `population_manager` presence when enabled, live roster membership, side parity, chronology (`0 <= entered_time_s <= last_transition_time_s <= elapsed_s`, `re_emerge_due_time_s >= entered_time_s`), `blend_population_density_per_km2 >= min_population_density_per_km2`, `Unit.status is UnitStatus.ACTIVE` for `CONCEALED` records, and `MoraleState not in {ROUTED, SURRENDERED}` for `CONCEALED` and non-incapacitated `DISPERSED` records. Any mismatch raises `ValueError` atomically before any runtime owner mutates.
- **Aggregation Coherence (`aggregation_state.py`)**:
  - `unconventional_engine` moves from `GLOBAL_AGGREGATION_COMPATIBLE_OWNER_NAMES` to `EMPTY_ONLY_AGGREGATION_OWNER_NAMES`, failing closed whenever `concealment.enabled` is `True` or any concealment record exists (while remaining aggregation-compatible when concealment is disabled and empty).
  - `population_manager` is registered in `GLOBAL_AGGREGATION_COMPATIBLE_OWNER_NAMES`.

---

## 6. Verification Plan & Non-Goals

### Verification Plan
1. **Unit tests**:
   - `PopulationManager` & `PopulationScenarioConfig` bounds/geometry/density/disposition validation, out-of-bounds zero-density guarantee, and `stage_state`/`commit_state` atomicity.
   - `GuerrillaConcealmentManager` / `UnconventionalWarfareEngine` blend probability scaling, disposition effects, Koopman-Washburn screening tick-size invariance, re-emergence cordon wait, forced discovery exposure window, terminal dispersal, cooldowns, max cycles, and RNG stream isolation (`COMBAT` vs `POPULATION`).
   - Updated `tests/unit/unconventional/test_guerrilla_retreat.py`, `tests/unit/checkpoint/test_engine_registration.py`, `tests/unit/checkpoint/test_subsystem_state.py`.
2. **Production integration tests**:
   - `SimulationRuntimeFactory` / `SimulationEngine` on realistic COIN scenarios proving:
     - Enabled vs. disabled control;
     - Populated vs. unpopulated blend failure / physical retreat control;
     - Populated blend success -> `MoraleRuntime` untouched (`STEADY`, `UnitStatus.ACTIVE`) -> FOW contact broken -> enemy targeting exclusion (`NO_CONTACT` / retargets overt enemy) -> movement pause -> objective control ceded -> victory `force_destroyed` & `morale_collapsed` accounting;
     - Reconstitution re-emergence -> returns to overt detection/targeting/combat;
     - COIN close-cordon screening discovery -> `GuerrillaDiscoveredEvent`, exposed (`concealment=0.0`), immediately targetable;
     - Catastrophic loss -> terminal `DISPERSED` accounting without morale rout;
     - FastAPI `RunManager` + `GET /api/runs/{id}/events` & replay frame exposure (`concealment_state` + side counts).
3. **Checkpoint & determinism tests**:
   - Fresh and in-place v119 continuation across `CONCEALED -> DISCOVERED / RE_EMERGED / DISPERSED` matching uninterrupted control identically;
   - Cross-process `PYTHONHASHSEED=1` vs `999` byte-identical checkpoint verification;
   - Atomic tamper/split-brain rollback tests (fabricated `ROUTED` morale on concealed unit, unknown unit ID, config fingerprint mismatch, future timestamps, density below threshold, missing `population_manager`, tampered `population_manager` density, aggregation rejection).
4. **Repository & regression gates**:
   - `ruff check`, `scripts/validate_scenario_data.py`, `scripts/validate_test_evidence.py`, `scripts/validate_docs_links.py`, `mkdocs build --strict`, and `scripts/evaluate_scenarios.py --seed 42 --no-details`.

### Non-Goals
- Shipped scenario YAMLs retain default `unconventional.concealment.enabled = False` and `population = None` so existing shipped scenario outcomes remain unchanged.
- Modifying `BattleManager._execute_morale` or `SimulationEngine` step `5a-pre` (reserved for Phase 120 / REM-033).
- Civilian displacement feedback loops (`CivilianManager` / `DisplacementEngine`) remain separate from the static/regional `PopulationManager` terrain density query boundary in this phase.
