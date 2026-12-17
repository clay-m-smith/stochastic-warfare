# Phase 122 — Multi-Battle Membership Topology (`REM-035`)

**Status:** Complete (pending coordinator backlog/roadmap/index landing)

**Base revision:** `829a215` (post-Wave 1 & Wave 2 `main`, including REM-040, REM-041, REM-050, REM-016, REM-049, REM-044, REM-020, and REM-042)

**Specification:** [Battle Membership Topology Contract](../specs/battle-membership-topology.md)

## Why this phase exists

Before Phase 122 (`REM-035`), `BattleManager`, `CampaignManager`, and
`SimulationEngine` collapsed tactical engagement membership into a single
theater-wide side-pair blob:

- `BattleManager.detect_engagement()` keyed existing battles by unordered side
  pair (`frozenset(b.involved_sides)`), preventing a second concurrent battle
  between the same two sides (`blue` vs `red`), and assigned **every active
  unit on both sides** (`ctx.units_by_side`) into `battle.unit_ids` as soon as
  any single opposing pair came within detection range.
- `BattleManager.execute_tick()`, `check_battle_termination()`,
  `resolve_battle()`, and `auto_resolve()`, as well as `SimulationEngine`'s
  minor-battle `auto_resolve` unit-count gate, iterated global
  `units_by_side` rather than exact `battle.unit_ids`.
- `SimulationEngine._step_interval()` did not reconcile active battle
  memberships during tactical ticks, so arriving reinforcements near an active
  fight never joined `battle.unit_ids`, converging battles never merged,
  separated forces never split or disengaged cleanly, and resolving one battle
  unconditionally wiped `det_eng.reset_scan_counts()` across unrelated
  concurrent fights.
- Checkpoint capture and restore (`DefaultBattleCheckpointExecutor`,
  `TacticalTargetingRuntime`, and
  `context_checkpoint._normalize_targeting_battle_memberships`) did not reject
  overlapping active battle memberships across concurrent battles.

Phase 122 replaces that shortcut with one deterministic, doctrinally grounded
spatial, command, and participation clustering topology that permits two or more
concurrent battles between the same side pair with **strictly disjoint** active
unit membership inside format `119`.

## Authoritative contract and Tier 1 military doctrine basis

Requirements from
[`docs/remediation-backlog.md`](../remediation-backlog.md#rem-035-battle-membership-collapses-each-side-pair-into-one-topology)
and
[`docs/development-phases-block13.md`](../development-phases-block13.md):

1. **Engagements, battles, and tactical Areas of Operations**:
   - **US Army ADP 3-90**, *Offense and Defense* (July 2019), Chapter 1, and
     **Joint Publication (JP) 3-0**, *Joint Campaigns and Operations*
     (June 2022), Chapters I and IV (published via
     `https://armypubs.army.mil` and `https://www.jcs.mil/Doctrine/`): an
     *engagement* is a tactical conflict between opposing maneuver forces, and a
     *battle* is a set of related engagements bounded in space and purpose
     within a tactical Area of Operations (AO). Separated sectors beyond mutual
     support conduct distinct concurrent battles even between the same two
     sides.
2. **Mutual support — supporting range and supporting distance**:
   - **US Army FM 3-90**, *Tactics* (May 2023), Chapters 1, 3, and 6, and
     **US Army FM 3-0**, *Operations* (October 2022): forces belong to the same
     tactical battle when they can exert fires into the engagement area
     (*supporting range*) or maneuver in time to assist an engaged friendly
     formation (*supporting distance*). Default friendly mutual-support radius
     is `0.5 * engagement_range_m` (`5,000 m` at the default `10,000 m`
     tactical engagement radius).
3. **Command cohesion within bounded tactical space**:
   - **US Army FM 3-90** and **FM 3-0**: subordinate units sharing an explicit
     tactical parent formation (`parent_id`, excluding side-wide virtual
     `f"{side}_hq"` roots) co-cluster within `command_support_range_m` (default
     `1.0 * engagement_range_m`, `10,000 m`), ensuring organic battalions fight
     cohesively without letting a theater HQ collapse distant sectors into one
     battle.
4. **Disengagement and break-contact hysteresis**:
   - **US Army FM 3-90**, Chapter 11, and **ADP 3-90**: breaking contact
     requires separating beyond the enemy's engagement and observation envelope.
     Active co-participants sustain membership up to
     `disengagement_range_mult * engagement_range_m` (default `2.0x`,
     `20,000 m`), preventing oscillation at the engagement boundary while
     keeping unengaged non-participants governed by fresh `engagement_range_m`.

**Material assumptions:** Planar 2D ENU distance (`math.hypot(dx, dy)`) governs
spatial clustering; default ratios (`mutual_support = 0.5x`,
`command_support = 1.0x`, `disengagement_range_mult = 2.0`) are typed,
configurable `BattleConfig` defaults validated as finite and non-negative
(`engagement_range_m > 0`, `disengagement_range_mult >= 1.0`). Active-battle
disjointness is a mandatory runtime invariant with no opt-out toggle
(`E = N/A`).

## Initial red evidence

Before production edits (at clean `829a215`), running the Phase 122 contract
unit suite:

```bash
uv run --no-sync pytest tests/unit/simulation/test_battle_membership_topology.py -q --tb=short
```

Result: **18 failed in 1.15s** (18/18 tests red — covering `BattleConfig`
spatial/command fields, two concurrent same-side `blue` vs `red` battles with
disjoint membership, distant non-participant exclusion, command-link cohesion
excluding virtual `{side}_hq`, order-invariant clustering, reinforcement join,
battle merge with deferred OODA & casualty transfer, disengagement split,
single-unit disengagement, battle-scoped `check_battle_termination` /
`resolve_battle` / `auto_resolve`, and fail-closed overlap rejection in
`BattleManager`, `TacticalTargetingRuntime`, and `context_checkpoint`).

## Production trace and implementation summary

`BattleConfig` (`engagement_range_m`, `mutual_support_range_m`,
`command_support_range_m`, `disengagement_range_mult`) ->
`CampaignManager.detect_engagements(ctx, battle_manager)` (initial /
`STRATEGIC` / `OPERATIONAL` at `15,000 m`) and pre-targeting `TACTICAL`
reconciliation in `SimulationEngine._step_interval()` (at `BattleConfig`
`10,000 m`, after proxy disaggregation and **before**
`prepare_tactical_interval(..., require_disjoint_memberships=True)`) ->
`BattleManager.detect_engagement()` (exact union-find clustering, reinforcement
join, lowest-`battle_id` merge, disengagement split, individual disengagement,
0-component pending-termination retention) -> battle-scoped `execute_tick()`
(with `interval_subsystem_scope(advance=(battle_idx == 0))` gating
context-global interval engines once per tick), `check_battle_termination()`,
`resolve_battle()`, `auto_resolve()`, logistics activity (`REM-020`),
multi-battle aggregation centroids & active-participant exclusion (`REM-016`),
conditional scan-count reset guard (scoping `REM-051` cleanly for Phase 138),
and strict v119 `TYPED_ATOMIC` battle & targeting checkpoint capture/restore.

### Files changed

- **`stochastic_warfare/simulation/battle.py`**:
  - Added typed `BattleConfig` fields and finite/bound validators
    (`engagement_range_m > 0`, `mutual_support_range_m >= 0`,
    `command_support_range_m >= 0`, `disengagement_range_mult >= 1.0`).
  - Added `validate_active_battle_disjointness()`, `_tactical_parent_id()`,
    `_units_command_linked()`, `_battle_units_by_side()` (strictly filters to
    `battle.unit_ids` while preserving `units_by_side`'s canonical
    scenario-authored side and unit processing order; retains bare-empty
    `unit_ids` fallback solely for legacy isolated synthetic tests),
    `_candidate_close_pairs()` (vectorized NumPy `<= 512`, Shapely `STRtree`
    `> 512`), `_cancel_deferred_ooda_for_units()`, and
    `interval_subsystem_scope(*, advance: bool)`.
  - Replaced `detect_engagement()` with deterministic union-find spatial,
    command, and participation reconciliation supporting concurrent same-side
    battles, order invariance, reinforcement join, lowest-`battle_id` merge
    (transferring historical casualties, wave assignments, and
    `_deferred_battle_ids`), disengagement split, single-unit disengagement,
    and pending-termination preservation.
  - Updated `prepare_tactical_interval()` with
    `require_disjoint_memberships: bool = False`, updated `execute_tick()`
    (preserving its exact 3-arg `(ctx, battle, dt)` signature) to execute
    strictly over `_battle_units_by_side()` and gate context-global interval
    subsystems once per tick, and scoped `check_battle_termination()`,
    `resolve_battle()`, and `auto_resolve()` strictly to
    `_battle_units_by_side()`.
- **`stochastic_warfare/simulation/campaign.py`**:
  - Forwarded `ctx=ctx` in `CampaignManager.detect_engagements()`.
- **`stochastic_warfare/simulation/engine.py`**:
  - Extracted `_handle_new_battles()` counting minor-battle `auto_resolve`
    eligibility strictly over `battle.unit_ids` and passing `ctx=ctx`.
  - Excluded active-battle participants from aggregation candidates before
    `_aggregate_with_logistics_sync()`.
  - Added pre-targeting tactical reconciliation at `TickResolution.TACTICAL`
    right before `prepare_tactical_interval(..., require_disjoint_memberships=True)`
    and wrapped each battle's `execute_tick()` in
    `interval_subsystem_scope(advance=(battle_idx == 0))`.
  - Guarded legacy global `det_eng.reset_scan_counts()` with
    `if not self._battle.active_battles:` so resolving one battle never wipes
    a surviving concurrent battle's FOW scan counts (`REM-051` Phase 138 scope).
  - Canonicalized `_compute_battle_positions()` over sorted `battle.unit_ids`
    and sorted sides.
- **`stochastic_warfare/simulation/battle_checkpoint_executor.py`**:
  - Enforced strict pairwise active-battle disjointness in `get_state()`
    (`RuntimeError` on overlap) and atomically in `stage_state()` (`ValueError`
    before mutation), preserving `_CHECKPOINT_VERSION == 119`.
- **`stochastic_warfare/simulation/context_checkpoint.py`**:
  - Enforced pairwise battle-membership disjointness in
    `_normalize_targeting_battle_memberships()`.
- **`stochastic_warfare/simulation/tactical_targeting.py`**:
  - Added `require_disjoint_memberships: bool = False` to `stage_interval()`
    and `_build_interval()`, enforced unconditionally (`True`) in
    `stage_state()` and `_interval_from_state()`, and enforced in production
    `SimulationEngine.step()`.
- **Specifications updated**:
  - Created [`docs/specs/battle-membership-topology.md`](../specs/battle-membership-topology.md).
  - Updated [`docs/specs/checkpoint-state.md`](../specs/checkpoint-state.md) and
    [`docs/specs/sensing-aware-tactical-standoff.md`](../specs/sensing-aware-tactical-standoff.md).
- **Tests added and updated**:
  - Added `tests/unit/simulation/test_battle_membership_topology.py` (18 unit
    tests).
  - Added `tests/integration/runtime/test_multi_battle_topology.py` (7
    production `SimulationRuntimeFactory` behavioral suites covering concurrent
    same-side battles, non-participant/logistics/objective/victory isolation,
    independent resolution, minor-battle `auto_resolve` scoping, reinforcement
    join vs distant exclusion, merge & split, concurrent FOW scan-count
    preservation, multi-battle aggregation centroids, and byte-identical
    replay).
  - Added `tests/integration/checkpoint/test_battle_topology_continuation.py`
    (3 v119 fresh/in-place continuation and 4-case atomic fail-closed
    overlap/unknown-unit corruption tests).
  - Updated legacy overlapping/stale-reinforcement fixtures in
    `tests/unit/simulation/test_simulation_engine.py`,
    `tests/integration/runtime/test_deferred_ooda.py`,
    `tests/integration/runtime/test_simulation_orchestration.py`,
    `tests/integration/checkpoint/test_targeting_continuation.py`, and
    `tests/integration/movement/test_runtime_diagnostics.py` (the latter with
    coordinator ownership approval `#69`).

## Scenario evaluation (`$evaluate-scenarios`)

Matched before/after evaluation via `scripts/evaluate_scenarios.py --no-details`
comparing clean baseline revision `829a215` (detached local clone) against the
finalized Phase 122 working tree across 16 diverse shipped scenarios (`--seed 42`)
plus the reinforcement fixture `test_campaign_reinforce` (`--seed 112`):

> **Catch during evaluation:** An initial run showed semantic divergence on
> four single-battle scenarios with non-alphabetical side order (`waterloo`:
> `['french', 'british']`, `stalingrad`/`kursk`: `['soviet', 'german']`,
> `midway`: `['usn', 'ijn']`) because `_battle_units_by_side()` initially
> iterated `sorted(involved_sides)` rather than preserving `units_by_side`'s
> canonical scenario-authored iteration order. Fixing `_battle_units_by_side()`
> to preserve `units_by_side` side order restored all four scenarios to 100%
> bit-for-bit `UNCHANGED` parity (12/17 unchanged; 0 regressions).

| Scenario | Seed | Baseline (`829a215`) | Phase 122 (`REM-035`) | Classification & causal basis |
|---|---:|---|---|---|
| `73_easting` | 42 | `blue`, 360 ticks, 1 cas, `issues=[]` | Identical | `UNCHANGED` |
| `eastern_front_1943` | 42 | `red`, 144 ticks, 12 cas, `issues=[]` | Identical | `UNCHANGED` |
| `falklands_san_carlos` | 42 | `blue`, 624 ticks, 5 cas, `issues=[]` | Identical | `UNCHANGED` |
| `golan_campaign` | 42 | `red`, 191 ticks, 94 cas, `issues=[]` | Identical | `UNCHANGED` |
| `halabja_1988` | 42 | `red`, 44 ticks, 3 cas, `issues=[]` | Identical | `UNCHANGED` |
| `korean_peninsula` | 42 | `blue`, 1,275 ticks, 19 cas, `issues=[]` | Identical | `UNCHANGED` |
| `kursk` | 42 | `soviet`, 163 ticks, 135 cas, `issues=[]` | Identical | `UNCHANGED` |
| `midway` | 42 | `usn`, 5 ticks, 8 cas, `issues=[]` | Identical | `UNCHANGED` |
| `stalingrad` | 42 | `german`, 98 ticks, 11 cas, `issues=[]` | Identical | `UNCHANGED` |
| `suwalki_gap` | 42 | `red`, 51 ticks, 16 cas, `issues=[]` | Identical | `UNCHANGED` |
| `time_on_target_validation` | 42 | `draw`, 720 ticks, 1 cas, `issues=['NO_MOVEMENT']` | Identical | `UNCHANGED` |
| `waterloo` | 42 | `british`, 312 ticks, 10 cas, `issues=[]` | Identical | `UNCHANGED` |
| `bekaa_valley_1982` | 42 | `blue`, 46 ticks, 8 cas, `issues=[]` | `blue`, 46 ticks, 9 cas, `issues=[]` | `EXPECTED CHANGE` — spatial clustering excludes 6 distant rear units from initial `battle_0000` (`59/65` engaged at tick 38) |
| `gulf_war_ew_1991` | 42 | `blue`, 4,320 ticks, 24 cas, `issues=[]` | `blue`, 4,320 ticks, 24 cas, `issues=[]` (minor fire/position deltas) | `EXPECTED CHANGE` — spatial clustering excludes 20 distant support/rear units from `battle_0000` (`84/104` engaged at tick 94) |
| `jutland` | 42 | `british`, 461 ticks, 10 cas, `issues=[]` | `british`, 185 ticks, 9 cas, `issues=[]` | `EXPECTED CHANGE` — separated squadrons excluded from initial battlecruiser engagement (`22/29` warships in `battle_0000` at tick 4) |
| `taiwan_strait` | 42 | `blue`, 49 ticks, 11 cas, `issues=[]` | `blue`, 111 ticks, 10 cas, `issues=[]` | `EXPECTED CHANGE` — distant Strait rear formations excluded from initial local engagement (`22/32` units in `battle_0000` at tick 0; 2 sequential battles) |
| `test_campaign_reinforce` | 112 | `draw`, 744 ticks, 9 cas, moved `10/3`, `issues=[]` | `draw`, 626 ticks, 10 cas, moved `13/0`, `issues=[]` | `EXPECTED IMPROVEMENT` — `reinforce_red_0002` (3 M1A2) spawns at `t=10800s` 2.8 km from active `battle_0002` and now joins it (`4->7` units) on arrival tick, moving 90 m west instead of remaining frozen (`MOVED: 0->1`, blue `9->10`) |

## Review gates (`$validate-conventions`, `$audit-determinism`, `$simplify`, `$cross-doc-audit`)

- **`$validate-conventions` (`CLEAN`)**: Zero Python `random`, module-level
  `np.random`, wall-clock `time`/`datetime.now`, `uuid`, or `print()` calls in
  touched production code; ENU meters throughout; typed Pydantic `BattleConfig`
  validators; strict `_CHECKPOINT_VERSION == 119` preserved; `ruff check`
  passed with zero findings across all 14 touched Python files.
- **`$audit-determinism` (`DETERMINISTIC`)**: All active-unit sorting,
  union-find parent selection, component ordering, battle-ID survivor merge
  selection, deferred-OODA cancellation, centroid calculation, and checkpoint
  validation iterate in canonical sorted order, while `_battle_units_by_side()`
  preserves `units_by_side`'s checkpoint-persisted scenario-authored order.
  Cross-process hash-seed probe on a 2-battle + non-participant + reinforcement
  FOW scenario (`seed=2025`, 5 ticks):
  - `PYTHONHASHSEED=1`: `171,670` bytes, `2` active battles, SHA-256
    `d333690816b4b38d0dc27141ddddba3ddc41a1cc2b797c3157fa298bf9f49c14`
  - `PYTHONHASHSEED=999`: `171,670` bytes, `2` active battles, SHA-256
    `d333690816b4b38d0dc27141ddddba3ddc41a1cc2b797c3157fa298bf9f49c14`
    (**byte-identical**).
- **`$simplify` (`READY AFTER IN-SCOPE FIXES`)**: Self-review caught and
  resolved three concrete defects prior to final verification:
  1. Preserved `BattleManager.execute_tick(ctx, battle, dt)`'s 3-argument
     signature via `interval_subsystem_scope(advance=...)` instead of a new
     keyword parameter that broke monkeypatched test wrappers.
  2. Preserved `units_by_side` scenario-authored side order in
     `_battle_units_by_side()`, eliminating unintended RNG-order flips on
     single-battle scenarios with non-alphabetical side names (`waterloo`,
     `stalingrad`, `kursk`, `midway`).
  3. Removed an unused `BattleContext` import from
     `tests/unit/simulation/test_battle_membership_topology.py`.
- **`$cross-doc-audit` (`CLEAN`)**: Reconciled
  `docs/specs/battle-membership-topology.md` (`interval_subsystem_scope` and
  `_battle_units_by_side` order), `docs/specs/checkpoint-state.md`, and
  `docs/specs/sensing-aware-tactical-standoff.md` against the finalized code;
  verified all links and strict MkDocs build.

## Verification evidence

All commands executed with `uv run --no-sync` on the finalized working tree
(base `829a215`):

```bash
uv run --no-sync pytest \
  tests/unit/simulation/ \
  tests/unit/checkpoint/ \
  tests/contracts/serialization/test_battle_executor_boundaries.py \
  tests/integration/runtime/test_multi_battle_topology.py \
  tests/integration/runtime/test_deferred_ooda.py \
  tests/integration/runtime/test_event_time_integrity.py \
  tests/integration/runtime/test_simulation_orchestration.py \
  tests/integration/runtime/test_production_regressions.py \
  tests/integration/checkpoint/test_battle_topology_continuation.py \
  tests/integration/checkpoint/test_targeting_continuation.py \
  tests/integration/checkpoint/test_aggregation_roundtrip.py \
  tests/integration/logistics/test_activity_demand.py \
  tests/integration/targeting/test_sensing_standoff.py \
  tests/integration/targeting/test_targeting_controls.py \
  tests/integration/movement/test_runtime_diagnostics.py \
  tests/integration/fires/test_time_on_target_runtime.py \
  -m "not slow" -q --tb=short -o addopts=
# 1915 passed in 715.83s (0:11:55) (0 failed, 0 skipped)

uv run --no-sync ruff check \
  stochastic_warfare/simulation/battle.py \
  stochastic_warfare/simulation/battle_checkpoint_executor.py \
  stochastic_warfare/simulation/campaign.py \
  stochastic_warfare/simulation/context_checkpoint.py \
  stochastic_warfare/simulation/engine.py \
  stochastic_warfare/simulation/tactical_targeting.py \
  tests/unit/simulation/test_battle_membership_topology.py \
  tests/unit/simulation/test_simulation_engine.py \
  tests/integration/runtime/test_multi_battle_topology.py \
  tests/integration/runtime/test_deferred_ooda.py \
  tests/integration/runtime/test_simulation_orchestration.py \
  tests/integration/checkpoint/test_battle_topology_continuation.py \
  tests/integration/checkpoint/test_targeting_continuation.py \
  tests/integration/movement/test_runtime_diagnostics.py
# All checks passed!

uv run --no-sync python scripts/validate_test_evidence.py
# exit 0 (587 annotated_definitions, 511 annotation_scopes, 157 behavioral_oracle, 376 structural_only)

uv run --no-sync python scripts/validate_docs_links.py
# exit 0 ({"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0})

uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase122-docs-site
# exit 0

git diff --check 829a215..HEAD
# exit 0
```

### Exclusions and residual limitations

- Full repository disjoint partitions (`standard`, `api`, `e2e`, `slow-only`,
  `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`, frontend
  `npm` checks, and the full 46-scenario sweep (including multi-minute
  `golan_heights` and `khafji`) were not run in this scoped worker slice; 17
  representative scenarios (16 shipped + `test_campaign_reinforce`) were
  compared directly against clean `829a215`.
- **Pre-existing base-revision drift (out of scope)**:
  `tests/integration/checkpoint/test_battle_executor_delegation.py::test_production_defaults_preserve_frozen_bytes_and_continuation`
  asserts a frozen v118 byte length (`66010`) predating Wave 2's `REM-042`
  `loadout_topology` and `REM-020` `logistics_runtime` context additions
  already present at clean `829a215` (`71939` bytes; our `battle` section on
  that single-battle scenario is unchanged). That file was intentionally left
  untouched.
- **Per-identity detection scan pruning (`REM-051` / Phase 138)**: Phase 122
  guards the legacy global `det_eng.reset_scan_counts()` call with
  `if not self._battle.active_battles:` so resolving one battle never wipes a
  surviving concurrent battle's scan counts; replacing the remaining global
  reset with fine-grained per-identity pruning remains owned by Phase 138.
- **Unowned synthetic targeting unit-test compatibility**: Six Phase 115 tests
  in `tests/integration/targeting/test_targeting_controls.py` and
  `test_sensing_standoff.py` directly construct overlapping `BattleContext`
  objects and invoke `prepare_tactical_interval()` outside
  `SimulationEngine.step()`. Retaining `require_disjoint_memberships: bool = False`
  as the direct-helper default while enforcing `True` unconditionally in
  `SimulationEngine.step()`, `TacticalTargetingRuntime.stage_state()` /
  `_interval_from_state()`, `context_checkpoint._normalize_targeting_battle_memberships()`,
  and `DefaultBattleCheckpointExecutor.get_state()` / `stage_state()` guarantees
  strict disjointness across 100% of production execution and v119 persistence
  without altering unowned Phase 115 test files.

## Postmortem

**Verdict:** Complete. Every Phase 122 / `REM-035` acceptance criterion is
verified through production-path `SimulationRuntimeFactory` / `SimulationEngine`
behavioral tests, v119 fresh and in-place checkpoint continuation, fail-closed
atomic rejection, cross-process hash-seed determinism, and matched before/after
scenario evaluation.

| Dimension | Verdict |
|---|---|
| Scope | On target; closed all `REM-035` multi-battle topology, spatial/command clustering, reinforcement join, merge, split, disengagement, consumer scoping, v119 persistence, and fail-closed requirements within strict file ownership (plus coordinator-approved `#69` updates to `tests/integration/movement/test_runtime_diagnostics.py`) |
| Quality | High; typed Pydantic `BattleConfig` validators, deterministic union-find clustering with `STRtree` scaling (`> 512`), zero swallowed exceptions, zero `ruff` findings, clean test-evidence and doc-link gates |
| Integration | Proven across `SimulationRuntimeFactory -> ScenarioLoader -> CampaignManager -> BattleManager -> SimulationEngine`, `TacticalTargetingRuntime`, `LogisticsRuntime` (`REM-020`), `AggregationEngine` (`REM-016`), `VictoryEvaluator`, FOW scan-count isolation, deferred OODA, and v119 `DefaultBattleCheckpointExecutor` / `context_checkpoint` |
| New deficits | None discovered; `REM-051` (Phase 138) remains the tracked follow-up for per-identity detection scan pruning |
| Validation | 1,915 unit/contract/integration/checkpoint/logistics/targeting/movement/fires tests, `PYTHONHASHSEED=1` vs `999` byte-identical checkpoint probe, 17-scenario matched `$evaluate-scenarios` comparison, `ruff check`, `validate_test_evidence.py`, `validate_docs_links.py`, `mkdocs build --strict`, and `git diff --check` all passed |
| Action items | Coordinator to update shared registries (`docs/remediation-backlog.md`, `docs/development-phases-block13.md`, `docs/devlog/index.md`, `mkdocs.yml`) on wave landing |

### Completion evidence matrix

| Stage | Status | Evidence locator |
|---|---|---|
| Declared | Yes | `BattleConfig` spatial/command/hysteresis fields & finite bound validators (`stochastic_warfare/simulation/battle.py`); [`docs/specs/battle-membership-topology.md`](../specs/battle-membership-topology.md); fail-closed validator tests in `tests/unit/simulation/test_battle_membership_topology.py`. |
| Loaded | Yes | `SimulationRuntimeFactory` -> `ScenarioLoader` -> `CampaignManager.detect_engagements(ctx, battle_manager)` -> `BattleManager` initial, strategic, operational, and tactical wiring (`stochastic_warfare/simulation/campaign.py`, `engine.py`, `battle.py`). |
| Wired | Yes | Pre-targeting tactical reconciliation in `SimulationEngine._step_interval()` before `prepare_tactical_interval(..., require_disjoint_memberships=True)`; `_battle_units_by_side()` scoping across `execute_tick`, `check_battle_termination`, `resolve_battle`, `auto_resolve`, `_handle_new_battles`, `interval_subsystem_scope`, logistics `REM-020`, aggregation `REM-016`, `_compute_battle_positions`, and scan-count reset guard. |
| Enabled | N/A | Mandatory runtime invariant — correct disjoint multi-battle membership has no disabled toggle. |
| Exercised | Yes | 18 unit tests (`tests/unit/simulation/test_battle_membership_topology.py`) and 7 production `SimulationRuntimeFactory` integration suites (`tests/integration/runtime/test_multi_battle_topology.py`) exercising `>= 2` concurrent same-side `blue` vs `red` battles, distant non-participants, reinforcement join, merge, split, disengagement, minor-battle `auto_resolve`, multi-battle aggregation centroids, and concurrent FOW scan-count isolation. |
| Outcome-affecting | Yes | Controlled multi-sector production scenarios proving independent battle resolution, isolated casualties/morale/logistics/objective control/victory, non-participant preservation, and verified matched `$evaluate-scenarios` deltas on `bekaa_valley_1982`, `gulf_war_ew_1991`, `jutland`, `taiwan_strait`, and `test_campaign_reinforce` (seed 112). |
| Persisted/exposed | Yes | Strict v119 (`_CHECKPOINT_VERSION == 119`) multi-battle `battle` and `tactical_targeting` persistence (`stochastic_warfare/simulation/battle_checkpoint_executor.py`, `context_checkpoint.py`, `tactical_targeting.py`), fresh & in-place mid-multi-battle and merge/split byte-exact continuation + 4-case atomic fail-closed overlap/unknown-unit rejection (`tests/integration/checkpoint/test_battle_topology_continuation.py`), and `PYTHONHASHSEED=1` vs `999` SHA-256 parity. |
