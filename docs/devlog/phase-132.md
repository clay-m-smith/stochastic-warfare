# Phase 132 — Scripted Scenario Action Integrity

**Status: Implementation and verification complete (`REM-045` ready to close at landing).**

## Contract & Scope

Phase 132 closes
[REM-045](../remediation-backlog.md#rem-045-scripted-scenario-actions-lack-a-typed-exact-once-runtime-owner)
from [Block 16](../development-phases-block16.md#phase-132-scripted-scenario-action-integrity)
starting from clean HEAD `dda56d8`.

Scope is strictly bounded to the four existing Fallujah scripted-action
families (`hbied_detonation`, `wp_fire_zone`, `unit_teleport`, and
`casualty_pulse`). Phase 132 does not introduce a general scripting language,
invent new action families, or modify `_CHECKPOINT_VERSION` (remains `119`).

### Production-Red Proof on Baseline `dda56d8`

Before editing production code, a direct production-path probe against clean
HEAD `dda56d8` confirmed the full REM-045 defect surface:

1. An out-of-order schedule `[t=20 hbied_detonation(bogus obstacle, missing unconventional_engine), t=10 casualty_pulse(4 casualties), t=10 wp_fire_zone(missing incendiary_engine)]`
   loaded without error through `CampaignScenarioConfig` and
   `SimulationRuntimeFactory`.
2. After stepping past `t=20s`, `campaign.scripted_events.completed` reported
   `[0, 1, 2]` even though both `unconventional_engine` and `incendiary_engine`
   were `None` and `obstacle_id='bogus'` did not exist.
3. The `casualty_pulse` handler popped all 4 entries off `unit.personnel`
   (`len(personnel): 4 -> 0`), left `unit.status == ACTIVE`, and published
   `recorded events: []` (zero casualty, damage, status, morale, or scripted
   lifecycle events).
4. Initial unit suite `tests/unit/simulation/test_scripted_actions.py` failed at
   collection with `ImportError: cannot import name 'ScriptedActionAttemptedEvent'`.

### Implemented Contract

1. **Strict discriminated union & canonical schedule validation**
   (`stochastic_warfare/simulation/scenario_config.py`):
   - Replaced `ScriptedEventConfig`'s string-plus-`params: dict[str, Any]` bag
     with an `Annotated` Pydantic v2 discriminated union (`discriminator="event_type"`)
     over four strict, frozen (`extra="forbid"`, `strict=True`,
     `allow_inf_nan=False`, `revalidate_instances="always"`, `frozen=True`)
     models: `HBIEDDetonationActionConfig`, `WPFireZoneActionConfig`,
     `UnitTeleportActionConfig`, and `CasualtyPulseActionConfig`.
   - Every action requires a trimmed non-empty `action_id` and finite
     non-negative `time_s <= duration_hours * 3600.0`.
   - `HBIEDDetonationActionConfig` requires exactly one of `obstacle_index`
     (non-negative strict int in range of `initial_ieds` targeting an `hbied`
     subtype) or `obstacle_id` (trimmed non-empty string) plus `target_unit_id`.
   - `WPFireZoneActionConfig` requires ENU `center` (2D/3D finite coords),
     `radius_m > 0`, `0 < fuel_load <= 1.0`, and `duration_s > 0`.
   - `UnitTeleportActionConfig` requires `unit_id` and ENU `position`.
   - `CasualtyPulseActionConfig` requires `unit_id` and strict integer
     `casualties >= 1`.
   - `CampaignScenarioConfig` rejects duplicate `action_id`, duplicate HBIED
     obstacle targets, duplicate same-time semantic targets (including 2D/3D
     zero-altitude `wp_fire_zone` center aliases), legacy `params` bags,
     non-JSON-native/bytes/bool-aliased fields, and noncanonical order (must be
     strictly increasing by `(time_s, event_type, action_id)`).
   - Tightened `InitialIEDConfig` with `extra="forbid"` and finite coordinate,
     positive `blast_radius_m`, bounded `concealment`, and trimmed `emplaced_by`
     validation.
   - Migrated all 11 declarations in
     `data/scenarios/fallujah_phase_line_fran/scenario.yaml` to the strict
     typed union with explicit `action_id` values and canonical ordering.

2. **Preflight owner/topology binding before runtime publication**
   (`stochastic_warfare/simulation/scenario_loader.py`):
   - Added `ScenarioLoader._validate_scripted_events()` before returning
     `SimulationContext`, rejecting missing owners (`UnconventionalWarfareEngine`,
     `IncendiaryDamageEngine`, `MoraleRuntime`), unknown or inactive or
     non-`hbied` obstacles, aliased duplicate `obstacle_index`/`obstacle_id`
     targets, unknown units, reinforcements targeted before deterministic
     `arrival_time_s`, crewless `casualty_pulse` targets, and out-of-extent
     terrain coordinates with `ScenarioReferenceError`.
   - Changed `_emplace_initial_ieds` to fail closed if `initial_ieds` is
     non-empty without `unconventional_engine`.
   - Constructed `IncendiaryDamageEngine` when `enable_fire_zones=True` and a
     `wp_fire_zone` action is declared (while keeping missing-owner rejection
     active when `enable_fire_zones=False` and no `initial_ieds` or
     `escalation_config` exists).

3. **Fail-closed authoritative lifecycle execution & atomic rollback**
   (`stochastic_warfare/simulation/campaign.py`,
   `stochastic_warfare/combat/unconventional.py`):
   - Eliminated all silent early returns and removed marking failed actions as
     completed (`fired_set.add(idx)` on exception).
   - Introduced `ScriptedActionDisposition` (`pending`, `attempted`,
     `committed`, `failed`) and immutable `ScriptedActionRecord` with read-only
     accessors (`scripted_schedule_digest`, `scripted_action_records`,
     `scripted_action_record`) and explicit retry boundary
     `retry_failed_scripted_actions(...)`. Automatic tick dispatch processes
     only due `pending` actions; failed actions remain explicitly `failed`
     until retried and are never duplicated once `committed`.
   - `hbied_detonation`: hardened `UnconventionalWarfareEngine` with public
     `has_ied`/`is_ied_active`/`get_ied`, double-detonation `ValueError`, and
     `active=True` rollback on publish failure; snapshots/rolls back full
     engine state on error and emits a typed receipt.
   - `wp_fire_zone`: validates live `IncendiaryDamageEngine`, terrain extent,
     and finite weather wind, snapshots/rolls back full engine state on error,
     and records exact `zone_id` receipt.
   - `unit_teleport`: validates active unit status, non-aggregated membership,
     terrain extent, and `MovementDiagnostics` topology; updates `unit.position`
     and `unit.heading` cleanly (zero `object.__setattr__` hacks), syncs active
     aggregates, publishes `UnitMovedEvent`, and rolls back atomically on error.
   - `casualty_pulse`: validates non-terminal status, non-empty effective crew,
     and `MoraleRuntime` ownership; applies deterministic KIA via
     `PersonnelManager.apply_casualty` (preserving roster length so unit health
     and API frame `hp` drop honestly rather than popping `unit.personnel`),
     transitions `Unit.status` (`DISABLED`/`DESTROYED`) against scenario
     thresholds, clears active routs, invokes `MoraleRuntime.check_transition`
     on surviving units **before** publishing `PersonnelCasualtyEvent`,
     `DamageEvent`, and `UnitDisabledEvent`/`UnitDestroyedEvent` (so a morale
     failure rolls back injuries, status, speed, rout, morale record, and
     `MORALE` RNG state atomically with zero phantom events and exact single
     emission upon retry).
   - Normalized failed-action `failure_reason` strings by trimming exception
     messages (omitting the `: <detail>` suffix for empty/whitespace-only
     exceptions) so `get_state() -> set_state()` always round-trips cleanly.

4. **v119 checkpoint persistence, typed lifecycle events, and recorder round-trip**
   (`stochastic_warfare/core/events.py`,
   `stochastic_warfare/simulation/recorder.py`,
   `stochastic_warfare/simulation/campaign.py`,
   `docs/specs/checkpoint-state.md`):
   - Added `ScriptedActionAttemptedEvent`, `ScriptedActionCommittedEvent`, and
     `ScriptedActionFailedEvent` to `stochastic_warfare/core/events.py`.
   - Normalized `UnitMovedEvent` (`from_pos`, `to_pos`) and `IEDDetonationEvent`
     (`position`) in `SimulationRecorder.stage_state()` so live and
     post-checkpoint `RecordedEvent` lists compare identically in Python.
   - Extended `campaign.scripted_events` inside v119 with canonical `actions`
     records (`ordinal`, `action_id`, `event_type`, `due_time_s`, `disposition`,
     `attempt_count`, `last_attempt_time_s`, `commit_time_s`, `effect_receipt`,
     `failure_reason`) alongside `schedule_sha256` and `completed`, rejecting
     in-flight `attempted` records, drifted schedules, malformed receipts,
     pre-due/post-due disposition mismatches, legacy v118 captures lacking
     typed `actions`, and cross-owner receipt disagreements (still-active IED,
     missing fire zone, non-KIA casualty member) atomically before mutation.
   - Synced [Checkpoint State Contract — Generic scripted schedule](../specs/checkpoint-state.md#generic-scripted-schedule).

## Completion Evidence Matrix

| Capability | D | L | W | E | X | O | P | Primary Verification Locators |
|---|---|---|---|---|---|---|---|---|
| Typed scripted scenario actions (`hbied_detonation`, `wp_fire_zone`, `unit_teleport`, `casualty_pulse`) | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/simulation/scenario_config.py`, `scenario_loader.py`, `campaign.py`, `recorder.py`, `combat/unconventional.py`, `core/events.py`, `data/scenarios/fallujah_phase_line_fran/scenario.yaml`; `tests/unit/simulation/test_scripted_actions.py` (32 schema/atomicity/lifecycle tests); `tests/integration/runtime/test_scripted_actions.py` (19 production `SimulationRuntimeFactory` controls covering all 4 families, outcome deltas, preflight rejections, rollback/retry with zero phantom events, deterministic replay, cross-owner tamper rejection, API frame/event serialization, evaluator harness counts, and Fallujah compatibility); `tests/integration/checkpoint/test_scripted_continuation.py` (fresh/in-place v119 continuation & tamper rejection); `tests/integration/runtime/test_execution_policy.py` (strict & degraded non-completed failure policy) |

*`E` is `N/A` per REM-045 because exact-once fail-closed execution of an authored due scripted action is a mandatory runtime integrity invariant, not an optional feature mode.*

## Verification Results

All commands run with `uv run --no-sync` on the final Phase 132 implementation
(anchored on clean HEAD `dda56d8`):

| Check | Command | Result |
|---|---|---|
| Core scripted, campaign, checkpoint, combat, contract & Fallujah (non-slow) suite | `uv run --no-sync pytest tests/unit/simulation/test_scripted_actions.py tests/integration/runtime/test_scripted_actions.py tests/integration/checkpoint/test_scripted_continuation.py tests/integration/runtime/test_execution_policy.py tests/unit/simulation/ tests/unit/unconventional/ tests/unit/combat/test_unconventional.py tests/unit/combat/test_unconventional_warfare_depth.py tests/unit/combat/test_fire_damage_regression.py tests/integration/checkpoint/test_catalog_revision.py tests/contracts/serialization/test_scenario_module_boundaries.py tests/validation/campaign/test_projection_contract.py tests/validation/historical/test_fallujah_phase_line_fran.py -m "not slow" -q --tb=short -o addopts=` | **1771 passed, 7 deselected** in 201.83s (0 failed, 0 skipped) |
| Fallujah slow runtime diagnostic suite | `uv run --no-sync pytest tests/validation/historical/test_fallujah_phase_line_fran.py -m slow -q --tb=short -o addopts=` | **7 passed, 6 deselected** in 105.72s (0 failed, 0 skipped) |
| API scenario validation & editor suite | `uv run --no-sync pytest tests/api/test_scenario_editor.py -q --tb=short -o addopts=` | **21 passed** in 34.59s (0 failed, 0 skipped) |
| Production scenario evaluation (`fallujah_phase_line_fran`, seed 42) | `uv run --no-sync python scripts/evaluate_scenarios.py --scenario fallujah_phase_line_fran --seed 42 --no-details --output /tmp/phase132-fallujah-eval.json` | **OK** (`40 ticks`, `200.0s`, `blue` winner via `force_destroyed`, `70 casualties`, `297 engagements`, `333/333 moved`, `0 issues`; unchanged vs Phase 115 baseline because default Fallujah ends before H+7h) |
| Full catalog & historical-claim data validation | `uv run --no-sync python scripts/validate_scenario_data.py` | **PASSED** (`0 errors, 0 warnings`; 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 initial units, 0 historical-claim audit deficits) |
| Static lint (`ruff`) on all 12 touched Python files | `uv run --no-sync ruff check stochastic_warfare/simulation/scenario_config.py stochastic_warfare/simulation/campaign.py stochastic_warfare/simulation/scenario_loader.py stochastic_warfare/simulation/recorder.py stochastic_warfare/combat/unconventional.py stochastic_warfare/core/events.py tests/unit/simulation/test_scripted_actions.py tests/unit/simulation/test_scenario_wiring.py tests/integration/checkpoint/test_scripted_continuation.py tests/integration/runtime/test_execution_policy.py tests/integration/runtime/test_scripted_actions.py tests/validation/historical/test_fallujah_phase_line_fran.py` | **All checks passed!** (exit 0) |
| Test evidence audit | `uv run --no-sync python scripts/validate_test_evidence.py` | **exit 0** (`587` annotated definitions, `511` scopes, `157` `behavioral_oracle`, `376` `structural_only`) |
| Docs link validation | `uv run --no-sync python scripts/validate_docs_links.py` | **exit 0** (`invalid_diagnostic: true`, `valid_exit_code: 0`) |
| Strict documentation build | `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase132-docs-site` | **exit 0** (0 errors, 0 warnings) |
| Whitespace / patch hygiene | `git diff --check dda56d8..HEAD` | **exit 0** |

### Determinism, Conventions & Simplification Audits

- **Conventions (`$validate-conventions`)**: `CLEAN`. Zero uses of Python
  `random`, global `np.random`, wall-clock time (`time.time`/`datetime.now`),
  `print()`, `object.__setattr__` position hacks, or `unit.personnel.pop()`
  in scripted-action production paths.
- **Determinism (`$audit-determinism`)**: `DETERMINISTIC`. Scripted action
  iteration is strictly ordered by canonical `(time_s, event_type, action_id)`.
  `hbied_detonation`, `wp_fire_zone`, and `unit_teleport` consume zero RNG;
  `casualty_pulse` selects affected crew deterministically from the tail of
  effective personnel and delegates surviving-unit morale transition checks
  exclusively to `MoraleRuntime` (backed by `RNGManager`'s `ModuleId.MORALE`
  stream), with full RNG rollback on failure. Same-seed fresh replays produce
  byte-identical checkpoints and identical `RecordedEvent` sequences.
- **Simplification (`$simplify`) & Verifier Audit**: `READY AFTER IN-SCOPE FIXES`.
  Self-review and independent verification (`@verifier-w1`) caught five concrete
  hardening items that were all fixed and re-verified before final commit:
  (1) moving `ScriptedActionAttemptedEvent` publication inside the dispatch
  `try:` block so a subscriber error cannot leave an action stuck in `ATTEMPTED`,
  (2) enforcing `effective_personnel_after == 0 => status_after == "DESTROYED"`
  in `_validate_effect_receipt`,
  (3) invoking `MoraleRuntime.check_transition` before publishing
  `PersonnelCasualtyEvent`/`DamageEvent`/`UnitDisabledEvent`/`UnitDestroyedEvent`
  so a morale failure emits zero phantom events and retries emit exactly once,
  (4) trimming failed-action `failure_reason` strings so empty/whitespace-only
  exceptions round-trip cleanly through `get_state() -> set_state()`, and
  (5) normalizing `wp_fire_zone` 2D/3D zero-altitude centers in duplicate-target
  validation.

### Exclusions & Residual Limitations

- **Unrun partitions**: Full repository disjoint partitions (`standard`,
  `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`,
  `benchmark-policy`, frontend `npm` checks, and Monte Carlo studies were not
  run in this worker slice.
- **Fallujah H+7h horizon**: Default `fallujah_phase_line_fran` still resolves
  at tick 40 (`200.0 s`) via `force_destroyed` before its first authored
  scripted action at `25200 s` (H+7h). Phase 132 preserves Fallujah's authored
  force balance and validates its migrated 11-action typed schedule and
  checkpoint round-trip while proving live execution, outcome deltas,
  rollback/retry, and checkpoint continuation for all four action families via
  dedicated production-path controls in
  `tests/integration/runtime/test_scripted_actions.py`.
- **Fire-zone burnout cadence**: `SimulationEngine._update_escalation` advances
  `IncendiaryDamageEngine.update_fire_zones(dt)` only on strategic ticks when
  `escalation_engine` is present, while `BattleManager` applies burn damage
  from active zones on tactical ticks whenever `enable_fire_zones=True`.
  Changing `engine.py`'s escalation cadence is outside REM-045 scope.
- **Shared registry files**: `docs/remediation-backlog.md`,
  `docs/development-phases-block16.md`, `docs/devlog/index.md`, and
  `mkdocs.yml` were intentionally left untouched per swarm file ownership;
  exact landing updates are included in the handoff report.

## Postmortem

- **Scope**: On target. All four existing scripted-action families
  (`hbied_detonation`, `wp_fire_zone`, `unit_teleport`, `casualty_pulse`) now
  use a strict discriminated union, preflight owner/target binding, fail-closed
  authoritative lifecycle execution with atomic rollback, explicit retry
  without duplicate effects, public typed lifecycle events, and v119
  cross-validated checkpoint persistence without expanding into a general
  scripting language or bumping `_CHECKPOINT_VERSION`.
- **Quality**: High. Every acceptance criterion has production-path behavioral
  proof (`SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession`),
  unscheduled outcome controls, negative fail-closed controls, deterministic
  replay, fresh and in-place checkpoint continuation, and cross-owner tamper
  rejection.
- **Integration**: Fully proven across `D/L/W/X/O/P=Yes` (`E=N/A`),
  `SimulationRecorder`, `RunManager._capture_frame`, `serialize_to_dict`,
  `scripts/evaluate_scenarios.py`, and `scripts/validate_scenario_data.py`.
- **New deficits**: None opened.
- **Action items**: None remaining before worker commit; coordinator applies
  the backlog/roadmap/devlog-index closure updates at landing after verifier
  sign-off.
