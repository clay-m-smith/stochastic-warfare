# Phase 124 — Scheduled CBRN and Nuclear Action Integrity

**Status: Implementation and verification complete (`REM-037` ready to close at landing).**

## Contract & Scope

Phase 124 closes
[REM-037](../remediation-backlog.md#rem-037-cbrn-has-no-typed-scheduled-action-boundary)
from [Block 13](../development-phases-block13.md#phase-124-scheduled-cbrn-and-nuclear-action-integrity)
starting from clean HEAD `2c1fe09`, governed by the
[Scheduled CBRN and Nuclear Action Specification](../specs/cbrn-scheduled-actions.md).

Scope covers the typed CBRN scenario schema, catalog-backed agent/delivery/warhead
loading, fail-closed `ScenarioLoader` topology/era/authorization preflight, exact-once
production execution of scheduled chemical/biological/radiological and nuclear actions
from `SimulationEngine`, sourced physical effect equations applied to authoritative
`unit.personnel` and equipment, and upgrading `cbrn_engine` from `LEGACY_CLONE` to
`TYPED_ATOMIC` inside checkpoint version `119` (`_CHECKPOINT_VERSION` untouched).

### Authoritative Military & Mathematical Citations

| Domain / Model | Authoritative Reference | Contract / Parameter Mapping |
|---|---|---|
| Nuclear blast overpressure & Mach-stem enhancement | Glasstone & Dolan, *The Effects of Nuclear Weapons*, 3rd ed. (DoD/ERDA, 1977), Ch. III, Figs. 3.73a–b | Hopkinson–Cranz cube-root scaling $Z = R / W^{1/3}$; surface burst $\Delta P = 9.5 \times 10^5 Z^{-2}$ psi (~12 psi @ 280 m, ~5 psi @ 440 m, ~2 psi @ 690 m for 1 kt); airburst Mach-stem factor $2.4 \times 10^6 Z^{-2}$ psi |
| Nuclear thermal fluence & burst-height partition | Glasstone & Dolan (1977), Ch. VII, §7.102, Figs. 7.36 & 7.40 | $Q = \eta \, W \cdot 10^{12} / (4\pi R^2 \cdot 10^4)$ cal/cm² with $\eta = 0.35$ (airburst) and $\eta = 0.23$ (surface burst attenuation) |
| Prompt ionizing radiation & ARS dose response | Glasstone & Dolan (1977), Ch. VIII (Figs. 8.33, 8.72) & Ch. XII (§12.108); NATO AMedP-8(C) | $D(R, W) = 6.0 \times 10^9 W e^{-R / 235} / R^2$ rem (~623 rem @ 700 m, ~85 rem @ 1000 m for 1 kt); ARS probit $\mathrm{LD}_{50/60} = 4.5$ Gy, $\mathrm{ID}_{50} = 2.0$ Gy, slope $3.0$; ground-burst crater radius $R_c = 12 \, W^{1/3}$ m |
| Instantaneous Gaussian puff dispersion | D. B. Turner, *Workbook of Atmospheric Dispersion Estimates* (EPA 999-AP-26, 1970), Ch. 3 | Ground-level instantaneous puff concentration with total reflection at $z = 0$ and initial burst spread $\sigma_{y0} = \max(0.5 r_0, 5\text{ m})$, $\sigma_{z0} = \max(0.1 r_0, 2\text{ m})$ combined in quadrature with Pasquill–Gifford travel sigmas |
| Chemical/biological probit casualty hazard & radiological DCF | FM 3-11.9 / NATO AMedP-8(C) (*Potential Military Chemical/Biological Agents and Compounds*); EPA FGR-12 | Tick-size-invariant conditional incremental survival hazard $(P(D_t) - P(D_{t-1})) / (1 - P(D_{t-1}))$; biological $\mathrm{LD}_{50}$ probit pathway (`anthrax`); radiological/fallout Gy conversion ($2.0 \times 10^{-4}$ Gy/s per mg/m³ for Cs-137; $1.0 \times 10^{-3}$ Gy/s per mg/m³ for fresh fallout) |
| MOPP protection, detection-tick exposure & release authority | FM 3-11 / JP 3-11 (*Operations in CBRN Environments*); ATP 3-11.32 (*Multi-Service TTP for CBRN Protection*); JP 3-72 (*Nuclear Operations*) | Units absorb detection/alarm-tick exposure at pre-alarm MOPP posture before surviving military units don MOPP-4; `civilian_noncombatant` never auto-dons MOPP-4; nuclear release strictly requires `national_command_authority` (`JP 3-72`) |

### Production-Red Proof on Baseline `2c1fe09`

Before editing production code, direct inspection and baseline `evaluate_scenarios.py --seed 42`
runs against clean HEAD `2c1fe09` confirmed the full REM-037 defect surface:

1. **Zero scheduled actions ever executed**: `cbrn_chemical_defense`, `cbrn_nuclear_tactical`,
   and `halabja_1988` all declared untyped `agent_releases` / `nuclear_detonations` dicts inside
   `cbrn_config: dict[str, Any] | None`, yet baseline `evaluate_scenarios.py --seed 42` emitted
   **zero** CBRN/nuclear events (`cbrn_evs={}`) across all three scenarios.
2. **Unloaded agent catalog & missing fallout agent**: `scenario_loader.py` instantiated an empty
   `AgentRegistry()`, never loading `data/cbrn/{agents,delivery,nuclear}/*.yaml`, and never
   registered `nuclear_fallout`.
3. **Broken puff-to-grid deposition**: `cbrn/engine.py:212` queried `compute_concentration(puff,
   puff.center_e, puff.center_n, ...)` where downwind distance `x == 0 <= 0` always returned `0.0`,
   so no puff could ever deposit into `ContaminationManager`.
4. **Heightmap TypeError on terrain channeling**: `cbrn/dispersal.py:249` passed `(e, n)` instead
   of `Position(e, n, 0.0)` to `Heightmap.elevation_at()`.
5. **Fabricated personnel count & discarded casualties**: `cbrn/engine.py:268` and
   `cbrn/nuclear.py:277,344` read `getattr(unit, "personnel_count", 10)` instead of authoritative
   `unit.personnel` and discarded returned casualty counts without mutating `unit.personnel`,
   `unit.status`, or electronic equipment.
6. **Pre-exposure instant MOPP-4 immunity**: `cbrn/engine.py:245` raised MOPP to 4 *before*
   computing protection factors, granting surprise-attacked MOPP-0 units instant 100% immunity.
7. **Broken nuclear scaling & unwired prompt radiation**: `cbrn/nuclear.py` used `_BLAST_K = 1e7`
   (~2.5× Glasstone & Dolan radii) and `_RAD_D0 = 1e5` (6 orders of magnitude too low), and never
   invoked prompt radiation in `detonate()`.
8. **Nondeterministic contamination iteration & `LEGACY_CLONE` checkpointing**:
   `cbrn/contamination.py` iterated unsorted sets and omitted `was_contaminated` from `get_state()`,
   and `context_checkpoint.py` classified `cbrn_engine` as `LEGACY_CLONE`.

### Implemented Contract

1. **Strict Typed Schema & Catalog Loader** (`stochastic_warfare/cbrn/config.py`,
   `stochastic_warfare/cbrn/catalog.py`, `stochastic_warfare/simulation/scenario_config.py`):
   - Replaced `CampaignScenarioConfig.cbrn_config: dict[str, Any] | None` with
     `CBRNScenarioConfig | None` (`extra="forbid"`, `frozen=True`, `allow_inf_nan=False`,
     `revalidate_instances="always"`, strict non-boolean numeric/int/bool validators).
   - Added `CBRNAuthorizationConfig`, `CBRNDeliveryAssetConfig`, discriminated union
     `ScheduledCBRNActionConfig` (`CBRNAgentReleaseActionConfig` | `CBRNNuclearDetonationActionConfig`),
     strict canonical ordering `(time_s, action_type, action_id)`, unique weapon-rack and action IDs,
     JP 3-72 `national_command_authority` requirement on nuclear actions, terrain-bound & duration checks,
     and explicit rejection of bare `cbrn` root keys and legacy untyped keys (`agent_releases`,
     `nuclear_detonations`, `threat_level`, `agent_types`, `detection_threshold`, `mopp_level_default`).
   - Added `CBRNCatalog.load(data_dir)` loading all YAML definitions from `data/cbrn/{agents,delivery,nuclear}/`
     plus canonical built-in `nuclear_fallout` (`AgentCategory.NUCLEAR_FALLOUT = 6`).

2. **Fail-Closed Preflight Topology & Era Gates** (`stochastic_warfare/simulation/scenario_loader.py`):
   - Added `ScenarioLoader._preflight_cbrn_plan()` before `_create_engines()` and before any
     `ModuleId.CBRN` RNG draw: enforces `era_config.disabled_modules`, `Era.MODERN`-only nuclear
     capability (`NuclearEffectsEngine` is `None` in WW1), WW1 historical chemical categories
     (`CHOKING`, `BLISTER`, `BLOOD` only — rejecting modern nerve/bio/rad/nuclear), live `ACTIVE`
     owner unit membership, unique operational `(source_equipment_index, weapon_id)` `WeaponAttachment`,
     weapon-category vs `delivery_method` compatibility, catalog agent/profile/warhead validation
     (disallowing direct loading of `nuclear_fallout`), payload capacity / warhead max yield /
     airburst capability caps, `authorization.authorized == True`, terrain extent, and initial
     weapon `[min_range_m, max_range_m]` envelope.

3. **Authoritative Production Execution & Sourced Physics** (`stochastic_warfare/cbrn/engine.py`,
   `nuclear.py`, `dispersal.py`, `casualties.py`, `contamination.py`, `events.py`,
   `stochastic_warfare/simulation/engine.py`):
   - Wired `SimulationEngine._update_environment()` to pass `unit_weapons`, `morale_runtime`,
     `destruction_threshold`, and `disable_threshold` into `CBRNEngine.update()`.
   - Executes due pending actions exact-once per logical tick in canonical order with 8-tier
     precondition precedence (`owner_unit_missing` > `owner_unit_inactive` > `delivery_weapon_missing`
     > `delivery_weapon_inoperable` > `authorization_revoked` > `insufficient_delivery_inventory` >
     `delivery_asset_reloading` > `target_out_of_range`), zero RNG draw / zero round debit on failure,
     `CBRNActionFailedEvent` / `CBRNActionExecutedEvent` lifecycle events, live weapon wear
     (`rounds_since_maintenance`), and full rollback snapshots (including terrain crater rollback)
     on unexpected error.
   - Replaced all fabricated `personnel_count` defaults with `unit_effective_personnel_count(unit)`
     operating on authoritative `unit.personnel`, applying deterministic junior-first tail casualties
     via `PersonnelManager.apply_casualty()` (preserving roster length for honest API `hp` drops),
     `UnitStatus` transitions, active-rout cleanup via `morale_runtime.rout_engine` when a unit
     is disabled/destroyed, real EMP disabling of electronic equipment
     (`SENSOR`, `COMMUNICATION`, `NAVIGATION`, `POWER`), and exact `PersonnelCasualtyEvent` /
     `DamageEvent` / `UnitDisabledEvent` / `UnitDestroyedEvent` publication.
   - Fixed Turner instantaneous puff deposition, `Heightmap.elevation_at(Position(...))`,
     ATP 3-11.32 pre-alarm detection-tick exposure, tick-size-invariant conditional incremental probit
     survival hazard (chemical, biological LD50, radiological/fallout ARS Gy), and Glasstone & Dolan
     surface vs airburst nuclear scaling with prompt radiation wired in `detonate()`.

4. **`TYPED_ATOMIC` v119 Checkpointing & Crater Sync** (`stochastic_warfare/simulation/context_checkpoint.py`,
   `runtime_context.py`, `recorder.py`, `stochastic_warfare/cbrn/engine.py`, `nuclear.py`):
   - Upgraded `cbrn_engine` from `LEGACY_CLONE` to `TYPED_ATOMIC` inside v119 (`_CHECKPOINT_VERSION == 119`
     unchanged) with `stage_state()` / `commit_state()` validating schema version (`cbrn_atomic_v1`),
     SHA-256 `configuration_fingerprint`, config equality, MOPP roster membership & bounds, asset
     owner/weapon bindings & inventory conservation (`initial - remaining == expended`), action
     chronology / tick-0 guard / disposition / receipt integrity, dispersal puffs, contamination
     grids + `was_contaminated` event-edge history, protection, casualty `assessed <= cumulative`,
     decon ops, and nuclear `detonation_count` + exact `crater_records` (`[r, c, before_elev, after_elev]`).
   - Synchronized ground-burst heightmap craters via `NuclearEffectsEngine.sync_terrain_from_records()`
     on `commit_state()` so both fresh post-detonation restores and in-place rewind restores match
     uninterrupted control runs bit-for-bit with zero IEEE-754 drift.
   - Normalized `affected_unit_ids` list → tuple in `SimulationRecorder.stage_state()` for
     `EMPEvent` and `CBRNActionExecutedEvent`.

5. **Shipped Scenario Migrations & Honest Snapshot Sync**:
   - Migrated `data/scenarios/cbrn_chemical_defense/scenario.yaml`,
     `data/scenarios/cbrn_nuclear_tactical/scenario.yaml`,
     `data/scenarios/halabja_1988/scenario.yaml`, and
     `data/scenarios/korean_peninsula/scenario.yaml` to strict typed `CBRNScenarioConfig` without
     modifying `documented_outcomes` or `sources`.
   - Updated the two causally affected seed-42 regression rows (`cbrn_nuclear_tactical`, `halabja_1988`)
     in `tests/validation/historical/test_accuracy.py` and synchronized the corresponding
     `regression.current-engine-terminal-snapshot` `content_sha256` and `ledger_sha256` in
     `data/validation/historical_claims.yaml` (approved by coordinator #64 & #74).

## Completion Evidence Matrix

| Capability | D | L | W | E | X | O | P | Primary Verification Locators |
|---|---|---|---|---|---|---|---|---|
| Typed scheduled CBRN & nuclear actions, catalog-backed sourced physics, fail-closed preflight, authoritative casualties/equipment/events, and v119 `TYPED_ATOMIC` checkpointing | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/cbrn/{config,catalog,engine,nuclear,dispersal,casualties,contamination,events}.py`, `stochastic_warfare/simulation/{scenario_config,scenario_loader,engine,context_checkpoint,runtime_context,recorder}.py`, `data/scenarios/{cbrn_chemical_defense,cbrn_nuclear_tactical,halabja_1988,korean_peninsula}/scenario.yaml`, `docs/specs/cbrn-scheduled-actions.md`; `tests/unit/cbrn/test_scheduled_cbrn_config.py` (27 schema/catalog/Glasstone–Dolan/Turner/FM 3-11/personnel tests); `tests/integration/runtime/test_cbrn_actions.py` (23 production `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession` controls: enabled/disabled, ancient/napoleonic/WW2/WW1 era gates, preflight rejections, chemical MOPP-0 vs MOPP-4, biological anthrax, radiological Cs-137, nuclear surface vs airburst + EMP electronics + crater + fallout, inventory/reload/owner/weapon/range/auth runtime failures with zero `CBRN` RNG draw, same-seed byte replay, `RunManager._capture_frame` & `serialize_to_dict` exposure); `tests/integration/checkpoint/test_cbrn_continuation.py` (25 v119 `TYPED_ATOMIC` tests: fresh & in-place byte continuation across ticks 0–4 with exact crater sync, 22 atomic tamper rejections + clean retry, disabled/WW1 cross-state rejection, `PYTHONHASHSEED=1` vs `987654` SHA-256 invariance) |

## Verification Results

All commands run with `uv run --no-sync` on the final Phase 124 implementation
(anchored on clean HEAD `2c1fe09`):

| Check | Command | Result |
|---|---|---|
| Phase 124 config, runtime & v119 checkpoint suite | `uv run --no-sync pytest tests/unit/cbrn/test_scheduled_cbrn_config.py tests/integration/runtime/test_cbrn_actions.py tests/integration/checkpoint/test_cbrn_continuation.py -v --tb=short -o addopts=` | **75 passed** in 172.12s (0 failed, 0 skipped) |
| Broad CBRN, wiring, resolution, era, checkpoint, contract, API editor & campaign library suite | `uv run --no-sync pytest tests/unit/cbrn/ tests/unit/simulation/test_scenario_wiring.py tests/unit/simulation/test_resolution_scenarios.py tests/unit/eras/test_feature_gates.py tests/unit/checkpoint/ tests/integration/checkpoint/test_catalog_revision.py tests/integration/runtime/test_execution_policy.py tests/integration/runtime/test_era_override_execution.py tests/contracts/serialization/ tests/api/test_scenario_editor.py tests/validation/scenarios/test_campaign_library.py -q --tb=short -o addopts=` | **805 passed** in 126.34s (0 failed, 0 skipped) |
| Historical integrity, accuracy contract (non-slow) & staged claim catalog suite | `uv run --no-sync pytest tests/unit/validation/test_historical_integrity.py tests/validation/historical/test_accuracy.py -m "not slow" -q --tb=short -o addopts=` and `tests/unit/validation/test_staged_catalog.py` | **44 passed, 4 deselected** (6.76s) + **18 passed** (7.83s) |
| Full catalog & historical-claim data validation | `uv run --no-sync python scripts/validate_scenario_data.py` | **PASSED** (`0 errors, 0 warnings`; 51 sensors, 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8390/8390 initial units, 0 historical-claim audit deficits) |
| Static lint (`ruff`) on all 21 touched Python files | `uv run --no-sync ruff check ...` | **All checks passed!** (exit 0) |
| Test evidence audit | `uv run --no-sync python scripts/validate_test_evidence.py` | **exit 0** (`587` annotated definitions, `511` scopes, `157` `behavioral_oracle`, `376` `structural_only`) |
| Docs link validation | `uv run --no-sync python scripts/validate_docs_links.py` | **exit 0** (`invalid_diagnostic: true`, `valid_exit_code: 0`) |
| Strict documentation build | `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase124-docs-site` | **exit 0** (0 errors, 0 warnings) |
| Whitespace / patch hygiene | `git diff --check 2c1fe09..HEAD` | **exit 0** |

### Baseline (`2c1fe09`) vs Phase 124 Scenario Evaluation (`evaluate_scenarios.py --seed 42`)

| Scenario | Baseline (`2c1fe09`) | Phase 124 (REM-037) | Causal Explanation |
|---|---|---|---|
| `cbrn_chemical_defense` | `blue` / `time_expired`, 438 ticks (3720s), 2 cas, 410 eng, 0 issues, **0 CBRN events** | `blue` / `time_expired`, 131 ticks (3660s), 4 cas, 0 eng, 0 issues (`CBRNRelease: 1`, `CBRNActionExecuted: 1`, `ContaminationDetected: 326`, `CBRNCasualty: 1`, `MOPP: 1`, `Cleared: 12`) | Scheduled `red_sarin_opening_barrage` from `red_m109a6_0000` now executes at `t=0`, destroys unprotected blue squad in ground-zero cell and forces surviving blue infantry into MOPP-4 while cloud drifts and decays cleanly |
| `cbrn_nuclear_tactical` | `red` / `time_expired`, 30 ticks (7285s), 4 cas, 14 eng, 0 issues, **0 CBRN events** | `red` / `force_destroyed`, 1 tick (5s), 10 cas, 0 eng, `WARN(NO_MOVEMENT, CENTROID_COLLAPSE_red)` (`NuclearDetonation: 1`, `EMP: 1`, `FalloutPlume: 1`, `CBRNActionExecuted: 1`, `ContaminationDetected: 14`) | Scheduled `red_tactical_10kt_strike` surface burst from `red_iraqi_2s3_battery_0002` now detonates at `t=0` over blue's clustered formation, destroying 10/10 blue units on tick 1 (`force_destroyed`); the evaluator's movement/centroid warning is a direct artifact of immediate tick-1 annihilation before any unit can displace |
| `halabja_1988` | `red` / `territory_control`, 44 ticks (220s), 3 cas, 8 eng, 0 issues, **0 CBRN events** | `draw` / `time_expired`, 55 ticks (173130s), 3 cas, 0 eng, 0 issues (`CBRNRelease: 2`, `CBRNActionExecuted: 2`, `ContaminationDetected: 32`, `CBRNCasualty: 12`, `Cleared: 17`) | Scheduled mustard (`t=0`) and sarin (`t=300`) barrages from `red_iraqi_2s3_battery_0008` now execute and kill the unprotected civilian units (`civilian_noncombatant` skips military auto-MOPP) before red infantry enters `halabja_town`; without a `force_destroyed` condition in the scenario YAML, the run resolves on `time_expired` |
| `calibration_urban_cbrn` | `red` / `force_destroyed`, 82 ticks (820s), 3 cas, 32 eng, 0 issues | **Unchanged** (`red` / `force_destroyed`, 82 ticks, 820s, 3 cas, 32 eng, 0 issues) | `cbrn_config` has `enable_cbrn: true` with zero scheduled actions |
| `korean_peninsula` | `blue` / `force_destroyed`, 1275 ticks (6375s), 19 cas, 71 eng, 0 issues | **Unchanged** (`blue` / `force_destroyed`, 1275 ticks, 6375s, 19 cas, 71 eng, 0 issues) | Removed 4 dead untyped keys (`threat_level`, `agent_types`, `detection_threshold`, `mopp_level_default`), wired `default_mopp_level: 0` |

### Determinism, Conventions & Simplification Audits

- **Conventions (`$validate-conventions`)**: `CLEAN`. Zero uses of Python `random`, global
  `np.random`, wall-clock time (`time.time`/`datetime.now`), `print()`, fabricated default
  `personnel_count=10`, or `unit.personnel.pop()` in CBRN production paths; all 21 touched
  Python files pass `ruff check` with zero warnings.
- **Determinism (`$audit-determinism`)**: `DETERMINISTIC`. All scheduled actions execute in
  canonical `(time_s, action_type, action_id)` order; contamination grids, detection/cleared
  cell events, dosage serialization, and unit exposure/nuclear loops iterate in explicit sorted
  order; all stochastic CBRN draws route exclusively through `RNGManager.get_stream(ModuleId.CBRN)`.
  Disabled controls and failed scheduled actions draw zero `CBRN` RNG values. Verified exact
  same-seed byte replay, fresh & in-place v119 continuation across all schedule phases, and
  `PYTHONHASHSEED=1` vs `987654` SHA-256 identity.
- **Simplification (`$simplify`)**: `CLEAN`. Self-review caught and resolved: (1) validating
  `payload_kind` before `rounds_required > rounds_available` in `CBRNScenarioConfig` for clearer
  fail-closed diagnostics, (2) exact `[r, c, before_elev, after_elev]` `crater_records`
  persistence and `sync_terrain_from_records()` after in-place rewind testing revealed ground-zero
  heightmap crater carryover into `apply_terrain_channeling()` at cell `[50][50]`, (3) breaking
  the per-agent unit exposure loop immediately when a unit transitions to `DESTROYED` within the
  same tick, and (4) invalidating `Heightmap._slope_grid` / `_aspect_grid` caches on crater edits.

### Exclusions & Residual Limitations

- **Unrun partitions**: Full repository disjoint partitions (`standard`, `api`, `e2e`,
  `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend
  `npm` checks, and multi-seed Monte Carlo studies were not run in this worker slice.
- **Scenario YAML force balance & victory conditions**: `cbrn_nuclear_tactical` triggers
  evaluator `NO_MOVEMENT, CENTROID_COLLAPSE_red` because its authored `t=0` 10 kt strike
  destroys blue on tick 1 before units move, and `halabja_1988` resolves `draw / time_expired`
  because it lacks a `force_destroyed` victory condition. Re-authoring scenario victory
  conditions or deployment spacing is intentionally outside REM-037 scope.
- **Shared registry files**: `docs/remediation-backlog.md`, `docs/development-phases-block13.md`,
  `docs/devlog/index.md`, and `mkdocs.yml` were left untouched per swarm file ownership; exact
  landing updates are included in the handoff message. (`data/validation/historical_claims.yaml`
  received the coordinator-approved #74 2-line digest sync for
  `regression.current-engine-terminal-snapshot` so `validate_scenario_data.py` exits 0 locally.)

## Postmortem

- **Scope**: On target. Replaced untyped `cbrn_config` dicts with strict typed Pydantic contracts,
  added catalog-backed preflight topology/era/authorization validation, wired exact-once
  scheduled chemical/biological/radiological/nuclear execution through `SimulationEngine` onto
  authoritative `unit.personnel` and equipment, aligned nuclear/dispersal/probit physics to
  Tier 1 references, and upgraded `cbrn_engine` to `TYPED_ATOMIC` inside v119 without bumping
  `_CHECKPOINT_VERSION`.
- **Quality**: High. Every REM-037 acceptance criterion has zero-mock production behavioral
  proof (`SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession`), including
  enabled/disabled, era-forbidden, MOPP, all 4 CBRN domains, runtime launcher/inventory/reload/
  range/auth failure precedence, API/recorder exposure, fresh and in-place v119 byte continuation
  with exact crater rollback/reapply, 22 atomic tamper rejections, and `PYTHONHASHSEED` invariance.
- **Integration**: Fully proven across `D/L/W/E/X/O/P=Yes`, `SimulationRecorder`,
  `RunManager._capture_frame`, `serialize_to_dict`, `scripts/evaluate_scenarios.py`,
  `scripts/validate_scenario_data.py`, and `scripts/validate_test_evidence.py`.
- **New deficits**: None opened.
- **Action items**: None remaining before worker commit; coordinator applies backlog/roadmap/
  devlog-index/mkdocs closure updates and re-syncs `historical_claims.yaml` on `main` at landing
  after `@verifier-w1` sign-off.
