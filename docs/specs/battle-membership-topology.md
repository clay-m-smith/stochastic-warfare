# Battle Membership Topology Contract

Status: Authoritative specification for Phase 122 (`REM-035`).

## Purpose and Scope

This specification replaces the legacy one-battle-per-side-pair and
global-side-roster shortcut in `BattleManager`, `CampaignManager`, and
`SimulationEngine` with one deterministic, spatially and command-grounded
multi-battle membership topology.

Affected boundaries:

- `stochastic_warfare/simulation/battle.py`: `BattleConfig`, `BattleContext`,
  `BattleManager.detect_engagement`, `BattleManager.validate_active_battle_disjointness`,
  `BattleManager.execute_tick`, `BattleManager.check_battle_termination`,
  `BattleManager.resolve_battle`, and `BattleManager.auto_resolve`
- `stochastic_warfare/simulation/campaign.py`: `CampaignManager.detect_engagements`
- `stochastic_warfare/simulation/engine.py`: initial engagement detection,
  strategic/operational/tactical engagement reconciliation, minor-battle
  auto-resolve counting, `_compute_battle_positions`, multi-battle tactical
  tick loop, interval-level subsystem gating, and scan-count reset scoping
- `stochastic_warfare/simulation/battle_checkpoint_executor.py`,
  `stochastic_warfare/simulation/tactical_targeting.py`, and
  `stochastic_warfare/simulation/context_checkpoint.py`: strict active-battle
  membership disjointness and known-unit validation across v119 checkpoint
  capture and atomic restore

## Military Doctrine Basis

All clustering, mutual-support, command-cohesion, merge, and disengagement
semantics are grounded in Tier 1 U.S. Army and Joint doctrine (published by the
Army Publishing Directorate at `https://armypubs.army.mil` and the Joint Chiefs
of Staff at `https://www.jcs.mil/Doctrine/`):

1. **Engagements, Battles, and Areas of Operations**:
   - **US Army ADP 3-90**, *Offense and Defense* (July 2019), Chapter 1, and
     **Joint Publication (JP) 3-0**, *Joint Campaigns and Operations*
     (June 2022), Chapters I and IV: an *engagement* is a tactical conflict
     between opposing maneuver forces; a *battle* is a set of related
     engagements bounded in space and purpose within a tactical Area of
     Operations (AO). Geographically separated engagements beyond mutual
     support are distinct concurrent battles, even between the same two sides.
2. **Mutual Support — Supporting Range and Supporting Distance**:
   - **US Army FM 3-90**, *Tactics* (May 2023), Chapters 1, 3, and 6, and
     **US Army FM 3-0**, *Operations* (October 2022): forces belong to the same
     tactical fight when they can exert direct or indirect fires into the
     engagement area (*supporting range*) or maneuver in time to assist an
     engaged friendly formation (*supporting distance*). Elements operating
     outside both supporting range and supporting distance (such as independent
     sector columns or turning-movement forces per FM 3-90) conduct separate
     tactical engagements without dragging theater-wide reserves into combat.
3. **Command Cohesion Within Tactical Bounds**:
   - **US Army FM 3-90** and **FM 3-0**: subordinate units sharing an explicit
     tactical parent formation (such as a battalion or carrier air group, not a
     theater-wide virtual division HQ) coordinate within a broader command
     supporting distance than unrelated units, while still remaining bounded by
     finite tactical space so a shared high-level HQ never collapses separated
     sectors across a theater.
4. **Disengagement and Break-Contact Hysteresis**:
   - **US Army FM 3-90**, Chapter 11, and **ADP 3-90**: disengaging (*breaking
     contact*) requires separating beyond the adversary's engagement and
     observation envelope. A spatial hysteresis factor (`disengagement_range_mult >= 1.0`,
     default `2.0x`) prevents units near the engagement boundary from
     oscillating rapidly into and out of battle membership.

## Requirements and Topology Rules

### Configuration (`BattleConfig`)

All spatial distances are planar 2D ENU meters (`math.hypot(dx, dy)`):

| Field | Type | Default | Constraint | Semantics |
|---|---|---|---|---|
| `engagement_range_m` | `float` | `10000.0` | finite, `> 0.0` | Tactical direct-contact radius for tactical reconciliation, join, merge, and base disengagement scale |
| `mutual_support_range_m` | `float \| None` | `None` (`0.5 * eng_range`) | if set: finite, `>= 0.0` | Friendly same-side mutual-support clustering radius |
| `command_support_range_m` | `float \| None` | `None` (`1.0 * eng_range`) | if set: finite, `>= 0.0` | Maximum distance at which units sharing a non-global tactical `parent_id` co-cluster |
| `disengagement_range_mult` | `float` | `2.0` | finite, `>= 1.0` | Hysteresis multiplier on effective `eng_range` for sustained contact, split, and disengagement termination |

Invalid values (`NaN`, `inf`, `<= 0` for `engagement_range_m`, `< 0` for support
radii, `< 1.0` for `disengagement_range_mult`, or booleans) are rejected
explicitly at `BattleConfig` construction and `detect_engagement` entry.

### Mandatory Invariant — Strict Active-Battle Disjointness

For every pair of distinct active battles $B_1 \neq B_2$ owned by
`BattleManager`:

$$B_1.\text{unit\_ids} \cap B_2.\text{unit\_ids} = \emptyset$$

- Multiple concurrent battles between the **same** unordered side pair
  (for example, two or more concurrent `blue` vs `red` battles) are permitted.
- Historical resolved or merged battles (`active == False`) retain their
  recorded membership for post-battle reporting and checkpoint audit; surviving
  active units from a resolved battle may participate in later battles.
- Every unit in an active battle must exist in the runtime roster.

### Deterministic Spatial, Command, and Participation Clustering

Given `units_by_side` and effective `eng_range`:

1. Validate pre-existing active battles are strictly pairwise disjoint (fail
   closed with `RuntimeError` if corrupted externally).
2. Collect all `UnitStatus.ACTIVE` units in canonical `(side, entity_id)` order
   and map each unit to its current active battle owner (if any).
3. Extract each unit's tactical parent identifier from `getattr(unit, "parent_id", None)`,
   excluding empty/whitespace values and side-wide virtual HQs (`f"{side}_hq"`).
   Two same-side active units `u` and `v` are command-linked if they share the
   same tactical parent or one is the other's tactical parent.
4. Build one undirected interaction graph $G = (V, E)$ over active units:
   - **Opposing sides (`side(u) != side(v)`)**:
     - If `u` and `v` currently belong to the **same** active battle: edge iff
       `dist_2d(u, v) <= eng_range * disengagement_range_mult`.
     - Otherwise (unengaged or different active battles): edge iff
       `dist_2d(u, v) <= eng_range`.
   - **Same side (`side(u) == side(v)`)**:
     - Base radius is `command_support_range` if command-linked, else
       `mutual_support_range`.
     - If `u` and `v` currently belong to the **same** active battle: threshold
       is `min(disengagement_range, base_radius * disengagement_range_mult)`.
     - Otherwise: threshold is `base_radius`.
     - Edge iff `dist_2d(u, v) <= threshold`.
5. Compute connected components of $G$. A component $C$ is **engaged** iff it
   contains active units from at least two distinct sides (which by construction
   requires at least one opposing contact edge). Sort engaged components by
   canonical key `(tuple(sorted(sides_in_C)), min(C), tuple(sorted(C)))`.
6. Map existing active battles to engaged components deterministically:
   - Each existing active battle $B$ (in ascending `battle_id` order) selects
     the engaged component maximizing `(len(C & B.unit_ids), -comp_index)` as
     its primary successor, if any overlap exists.
   - **Continuation & Reinforcement Join**: when one existing battle $B$ claims
     component $C$, `B.unit_ids` retains its historical non-active casualties
     plus $C$. Unengaged units or arriving reinforcements in $C$ join $B$.
   - **Battle Merge**: when two or more existing battles claim the same
     component $C$, the canonically lowest `battle_id` survives. Every absorbed
     battle transfers its historical non-active units, matching wave
     assignments, and deferred OODA ownership (`_deferred_battle_ids`) to the
     survivor and transitions to `active = False`.
   - **Disengagement Split**: when an engaged component $C$ is claimed by no
     existing battle, a new `BattleContext` (`battle_{next_battle_id:04d}`) is
     allocated. Any active units moving from a prior battle transfer their wave
     assignments and deferred OODA ownership cleanly to the new battle and are
     removed from their prior battle's active membership.
   - **Individual Disengagement**: active units previously belonging to a
     continuing battle that fall into a single-side unengaged component are
     removed from that battle's `unit_ids` and `wave_assignments`, and any
     deferred OODA state for those units is cancelled cleanly when `ctx` is
     available.
   - **Pending Termination Preservation**: an existing active battle whose
     active units have zero overlap with every engaged component (for example,
     all opposing forces eliminated or fully beyond `disengagement_range`) is
     left intact for `check_battle_termination()` and `resolve_battle()` to
     finalize with accurate casualties and termination cause.

### Production Loop & Consumer Routing

- **Cadence & Reconciliation**:
  - `SimulationEngine.__init__`, `STRATEGIC`, and `OPERATIONAL` steps invoke
    `CampaignManager.detect_engagements(ctx, self._battle)` using
    `CampaignConfig.engagement_detection_range_m` (`15000.0 m` default).
  - `TACTICAL` steps reconcile active battles, reinforcement joins, merges,
    splits, and newly engaged sectors right **before** `prepare_tactical_interval`
    using `BattleConfig.engagement_range_m` (`10000.0 m` default), after
    disaggregating any aggregate proxy entering `disaggregate_distance_m`.
  - Reconciling before `prepare_tactical_interval` guarantees that the tick's
    `TacticalTargetingRuntime.prepared_interval`, movement diagnostics, OODA
    routing, and checkpoint snapshots agree identically on exact `battle.unit_ids`.
- **Exact Battle-Scoped Execution**:
  - `execute_tick`, `_execute_movement`, `_execute_engagements`, `_execute_morale`,
    ground/air/naval posture updates, suppression decay, mine/IED/environmental/fire-zone
    passes, `check_battle_termination`, `resolve_battle`, and `auto_resolve`
    all operate strictly on `battle.unit_ids` via `_battle_units_by_side()`
    (preserving `units_by_side`'s canonical scenario-authored side and unit
    processing order so single-battle RNG draw ordering matches baseline
    identically; non-participants and units in other concurrent battles are
    never mutated or counted).
  - Context-global interval updates inside `execute_tick` (`order_execution.update`,
    in-flight missile advancement, carrier CAP update, and decoy degradation)
    execute once per tactical interval via
    `BattleManager.interval_subsystem_scope(advance=(battle_idx == 0))` (leaving
    the 3-argument `execute_tick(ctx, battle, dt)` signature intact), never once
    per concurrent battle.
  - Minor-battle `auto_resolve` unit-count gating in `SimulationEngine` counts
    only active units in `battle.unit_ids`.
  - Logistics activity (`REM-020`) reads `battle.unit_ids` so non-participants
    stay at IDLE/MARCH demand while battle participants pay COMBAT once.
  - Aggregation (`REM-016`) computes one centroid per active battle in canonical
    `battle_id` order from `battle.unit_ids`, and `SimulationEngine` prevents
    active-battle participants from being aggregated.
  - Campaign victory evaluation (`VictoryEvaluator`) reads untouched
    non-participant positions, statuses, and morale alongside exact battle
    outcomes.
  - Legacy global detection scan-count reset (`REM-051` scope, Phase 138) runs
    only when no active battles remain (`not self._battle.active_battles`), so
    resolving one battle never silently wipes an unrelated concurrent battle's
    scan counts.

### Non-Goals

- Does not replace `REM-051`'s global detection scan-count reset with
  per-identity scan pruning (tracked in Phase 138).
- Does not change `REM-021` Class III/V authority, `REM-045` scripted actions,
  or `REM-046` deception checkpoints.
- Does not introduce an optional "disable correct membership" flag: strict
  disjoint multi-battle membership is a mandatory runtime invariant (`E = N/A`).

## State and Checkpoint Persistence (v119 Compatible)

`_CHECKPOINT_VERSION` remains `119` with zero top-level key churn:

- `battle.battles[battle_id]` persists exact `battle_id`, `start_tick`,
  `start_time`, `involved_sides`, `active`, `ticks_executed`, `unit_ids`,
  `wave_assignments`, and `battle_elapsed_s`.
- `DefaultBattleCheckpointExecutor.get_state()` rejects overlapping active
  battle memberships before serialization.
- `DefaultBattleCheckpointExecutor.stage_state()` validates strict pairwise
  disjointness across all `active=True` battles and rejects overlapping active
  memberships or unknown `unit_ids` atomically before commit.
- `context_checkpoint._normalize_targeting_battle_memberships()` and
  `TacticalTargetingRuntime.stage_state()` / `_interval_from_state()` enforce
  strict disjointness across persisted `battle_memberships` and reject
  overlapping or unknown unit memberships atomically before commit.
- `SimulationEngine.step()` enforces strict active-battle disjointness via
  `BattleManager.validate_active_battle_disjointness()` and
  `prepare_tactical_interval(..., require_disjoint_memberships=True)`.

## Completion Evidence Trace

| Stage | Status | Proof Path |
|---|---|---|
| Declared | Yes | `BattleConfig` spatial/command fields & validators; `BattleContext` membership contract |
| Loaded | Yes | `SimulationRuntimeFactory` / `ScenarioLoader` / `CampaignManager` -> `BattleManager` |
| Wired | Yes | `SimulationEngine` initial, strategic, operational, and pre-targeting tactical reconciliation; battle-scoped tick/termination/resolution/auto-resolve |
| Enabled | N/A | Mandatory runtime invariant — correct battle membership has no disabled toggle |
| Exercised | Yes | Production `SimulationRuntimeFactory` tests with >= 2 concurrent same-side battles, non-participants, join, merge, split, and auto-resolve |
| Outcome-affecting | Yes | Controlled multi-sector production scenarios proving independent resolution, isolated casualties/morale/logistics/victory, and non-participant preservation |
| Persisted/exposed | Yes | Fresh & in-place v119 byte `checkpoint()`/`restore()` continuation mid-multi-battle + atomic fail-closed overlap/unknown-unit rejection |
