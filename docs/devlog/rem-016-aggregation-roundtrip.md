# REM-016 - Aggregation Subclass, Weapon, Sensor, and Supply Attachment Round Trip

**Status:** Complete (awaiting coordinator landing in shared registries)

**Base revision:** `4f47565`

## Problem statement

Prior to this remediation, force aggregation in `AggregationEngine` only
permitted equipmentless base `Unit` constituents with empty `weapon_states`,
`sensor_states`, and `supply_inventory`. Production units with concrete
subclasses (`GroundUnit`, `AerialUnit`, `NavalUnit`, `AirDefenseUnit`,
`SupportUnit`), live weapon instances, live sensor instances, or supply
attachments rejected with a blanket REM-016 error, and naive disaggregation
could not reconstruct concrete subclasses or re-attach live equipment-linked
weapon/sensor/supply state without losing combat fidelity or breaking
`SimulationContext` invariants.

## Implemented contract

### 1. Dedicated strict staging and reconstruction helper (`aggregation_state.py`)

Added `stochastic_warfare/simulation/aggregation_state.py` to keep
`aggregation.py` cohesive and provide strict, zero-RNG staging and
reconstruction across every constituent attachment boundary:

- **Fixed unit-class allowlist** (`ALLOWED_AGGREGATION_UNIT_CLASSES`):
  strictly permits only `Unit`, `GroundUnit`, `AerialUnit`, `NavalUnit`,
  `AirDefenseUnit`, and `SupportUnit` matching
  [`checkpoint-state.md`](../specs/checkpoint-state.md#aggregation-state).
  Never dynamically imports classes and never downgrades subclasses to base
  `Unit`.
- **Canonical constituent validation** (`stage_constituent_unit_state`,
  `reconstruct_constituent_unit`): enforces exact per-class key topology,
  finite numbers, strict non-boolean integer enums, non-negative bounds,
  unique personnel `member_id` and equipment `equipment_id` ordering, and
  canonical round-trip normalization across JSON `list`/`tuple` conversions.
- **Live weapon, sensor, and supply snapshots** (`stage_weapon_states`,
  `stage_sensor_states`, `stage_supply_inventory`,
  `capture_unit_supply_snapshot`): captures and validates complete per-unit
  weapon state (`rounds_by_type`, `missiles`, `total_rounds_fired`,
  `rounds_since_maintenance`, `equipment_condition`, `equipment_operational`,
  `last_fire_time_s`), sensor state (`equipment_condition`,
  `equipment_operational`), and supply state (`items`, `max_supplies`, and
  enabled `LogisticsRuntime` cadence/boundary/route-condition metadata).
- **Deterministic proportional attrition and displacement**
  (`AggregationAttrition`, `allocate_proportional_losses`,
  `compute_aggregate_summary`, `apply_attrition_and_displacement_to_unit`):
  composes fractional personnel, equipment, ammunition, and supply losses
  multiplicatively while aggregated; distributes personnel KIA via
  deterministic Hamilton / largest-remainder allocation with zero RNG draws;
  degrades equipment condition, `NavalUnit.hull_integrity`, weapon ammo and
  maintenance counters, `AirDefenseUnit.ready_missiles`, and supplies; and
  translates restored constituent positions by proxy displacement.
- **Runtime loadout reconstruction and preflight**
  (`build_and_apply_constituent_loadouts`,
  `validate_archived_constituent_loadouts`): rebuilds weapons and sensors
  deterministically through `RuntimeLoadoutBuilder`, validates exact weapon
  and sensor IDs, compatible ammunition topology, and equipment condition /
  operational consistency against the captured unit snapshot, hydrates live
  states, and preserves exact object identity
  (`attachment.weapon.equipment is unit.equipment[source_equipment_index]`
  and `attachment.sensor.equipment is unit.equipment[source_equipment_index]`).
- **Atomic owner coordination and fail-closed boundary**
  (`stage_movement_diagnostics_replacement`, `stage_supply_aggregation`,
  `stage_supply_disaggregation`, `commit_supply_plan`,
  `unsupported_aggregation_owner_names`): coordinates `units_by_side`,
  `MoraleRuntime` / `morale_states`, `TacticalTargetingRuntime`,
  `RuntimeLoadoutBuilder` / loadout projections, `MovementDiagnostics`
  (preserving contiguous zero-based per-tick ordinals and rejecting active
  targeting memberships referencing removed units), and both standalone
  `StockpileManager` and enabled `LogisticsRuntime`. Permits global/stateless
  engines and empty per-unit C2/optional engines while rejecting populated
  uncoordinated owners (`ato_engine`, `roe_engine`, `order_execution`,
  `ooda_engine`, `planning_engine`, `comms_engine`, `maintenance_engine`,
  `medical_engine`, `adaptation_engine`, `indirect_fire_engine`,
  `carrier_ops_engine`), FOW/detection references to outgoing or archived
  constituents, non-empty `order_records`, commander/school/CBRN/space/EW
  suites, forged builders/diagnostics, and unknown `*_engine` attributes
  atomically before mutation.

### 2. Aggregation, checkpoint, runtime context, and engine hooks

- `stochastic_warfare/simulation/aggregation.py`: added `attrition` to
  `AggregateUnit` and serialized checkpoints, `sync_proxy_positions(ctx)`,
  and `apply_aggregate_losses(...)` with rollback safety; upgraded
  `snapshot_unit`, `aggregate`, `disaggregate`, `check_disaggregation_triggers`,
  and `get_state`/`set_state` to execute full atomic round-trips with zero
  RNG draws and coherent terminal `DESTROYED`/`DISABLED` status handling on
  100% attrition.
- `stochastic_warfare/simulation/context_checkpoint.py`: upgraded
  `_CheckpointAggregateMoraleTopology` and
  `_checkpoint_aggregate_morale_topology` to validate complete multi-subclass
  constituent snapshots, weapons, sensors, supply inventories, and attrition
  in one strict pass without changing `_CHECKPOINT_VERSION` (`119`).
- `stochastic_warfare/simulation/runtime_context.py`: updated active-aggregate
  checkpoint capture and restore to pass incoming checkpoint state and
  archived constituent IDs to `unsupported_aggregation_owner_names`, exclude
  active aggregate proxies from `loadout_builder.build(...)` while enforcing
  exact empty proxy loadout bindings, and preflight every archived constituent
  snapshot against `RuntimeLoadoutBuilder` before mutating live state.
- `stochastic_warfare/simulation/engine.py`: added proxy position sync after
  `STRATEGIC`, `OPERATIONAL`, and `TACTICAL` movement/battle updates,
  pre-aggregation movement activity notification for enabled
  `LogisticsRuntime`, and `OPERATIONAL`-resolution disaggregation trigger
  checks before engagement detection so approaching proxies disaggregate
  before entering battle.
- `docs/specs/checkpoint-state.md`: updated the `Aggregation state` section
  to document the REM-016 contract and fail-closed owner boundary.

## Completion Evidence Matrix

| Gate | Status | Evidence & Locators |
|---|---|---|
| **D** (Data / Schema) | **Yes** | Strict fixed 6-class allowlist (`ALLOWED_AGGREGATION_UNIT_CLASSES`), exact per-class/personnel/equipment/weapon/sensor/supply/attrition schema validation in `stochastic_warfare/simulation/aggregation_state.py` and `stochastic_warfare/simulation/context_checkpoint.py`; verified across all 6 allowlisted classes (`TestAllAllowlistedSubclassesRoundtrip`) and all 5 concrete `data/units/` catalog subclasses (`m1a2`, `patriot`, `hemtt`, `ddg51`, `a10a`) in `tests/integration/checkpoint/test_aggregation_roundtrip.py::test_production_all_five_catalog_subclasses_checkpoint_roundtrip`. |
| **L** (Loader / Construction) | **Yes** | Production `SimulationRuntimeFactory().prepare_config(...)` -> `PreparedScenario.build(..., strict_mode=True)` -> `RuntimeSession` builds real catalog units, `RuntimeLoadoutBuilder`, `MoraleRuntime`, `TacticalTargetingRuntime`, `MovementDiagnostics`, `FogOfWarManager`, and enabled `LogisticsRuntime` across all 20 tests in `tests/integration/checkpoint/test_aggregation_roundtrip.py`. |
| **W** (Wiring / Production Loop) | **Yes** | `SimulationEngine._step_interval()` executes auto-aggregation, proxy movement sync, pre-aggregation logistics activity notification, and `STRATEGIC`/`OPERATIONAL` disaggregation triggers while maintaining exact `SimulationContext` coherence (`units_by_side`, `unit_weapons`, `unit_sensor_attachments`, `unit_sensors`, `equipment_resolutions`, `morale_runtime`/`morale_states`, `tactical_targeting`, `movement_diagnostics`, `logistics_runtime`/`stockpile_manager`). |
| **E** (Enabled vs Disabled Control) | **Yes** | `tests/integration/checkpoint/test_aggregation_roundtrip.py::test_production_enabled_vs_disabled_aggregation_lifecycle_and_checkpoint` proves `AggregationConfig(enable_aggregation=True)` auto-aggregates distant forces, syncs moved proxies, checkpoints/restores byte-identically, and triggers disaggregation, whereas the paired `AggregationConfig(enable_aggregation=False)` control never creates proxies and keeps individual units intact. |
| **X** (Execution & Behavioral Fidelity) | **Yes** | `tests/integration/checkpoint/test_aggregation_roundtrip.py::test_production_multiclass_aggregation_checkpoint_while_aggregated_and_after_disaggregation` proves mutated concrete `GroundUnit`s restore exact subclass fields, weapon ammo/cooldown/maintenance, sensor condition, and live `EquipmentItem` object links, then approach and fire live shots (`shots_after > shots_before`); `test_production_logistics_runtime_aggregation_checkpoint_continuation` proves enabled `LogisticsRuntime` depot/unit inventory cadence; `test_production_attrition_while_aggregated_checkpoint_continuation` and `tests/unit/simulation/test_aggregation.py::TestProportionalAttritionAndMovement` prove deterministic proportional personnel/equipment/ammo/supply attrition and movement displacement with zero RNG consumption. |
| **O** (Observability & Failure Boundaries) | **Yes** | Fail-closed atomic rejection with zero live state mutation proven across unit (`tests/unit/simulation/test_aggregation.py::TestFailClosedValidationAndAtomicity`), morale (`tests/integration/morale/test_state_aggregation.py`, `tests/integration/morale/test_state_ownership.py`), and production byte-checkpoint (`tests/integration/checkpoint/test_aggregation_roundtrip.py::test_production_checkpoint_rejects_corrupted_aggregates_atomically`) suites covering unknown `unit_class`, malformed subclass/weapon/sensor/supply/attrition snapshots, duplicate IDs, side mismatches, non-empty proxy loadouts, forged `loadout_builder`, and populated uncoordinated owners (`ato_engine`, `roe_engine`, `order_execution`, `commander_engine`). |
| **P** (Persistence / Checkpoint Continuation) | **Yes** | Exact byte-for-byte `SimulationEngine.checkpoint()` / `restore()` continuation proven both **while aggregated** (preserving archived constituent snapshots, attrition, and enabled `LogisticsRuntime`) and **after disaggregation** (into both fresh unaggregated sessions and actively aggregated cross-topology sessions) with bit-for-bit final checkpoint equality against uninterrupted production controls. |

## Review gates

- **`$validate-conventions`**: Verified type hints, strict fail-closed validation,
  ENU meter coordinates, logical simulation clock only, `get_logger(__name__)`
  logging, zero `print()`, zero dynamic class imports, and zero `ruff` errors
  across all touched production and test files.
- **`$audit-determinism`**: Audited `aggregation.py` and `aggregation_state.py`
  for RNG discipline (zero `random`, zero global `np.random`, zero draws from
  `self._rng` across aggregate, attrition, checkpoint round-trip, and
  disaggregate — verified directly via `bit_generator.state` and
  `rng_manager.get_state()` equality), canonical sorted iteration over unit IDs,
  sides, supply classes, and observation ticks, and canonical tuple/list
  normalization across JSON round-trips.
- **`$simplify`**: Extracted `_note_moved_units_for_aggregation_logistics` in
  `engine.py` to remove duplicated strategic/operational activity notification,
  wrapped `apply_aggregate_losses` in atomic rollback, and sorted set-deletion
  loops in `aggregation.py` and `aggregation_state.py`.

## Verification commands and results

All commands were executed inside the clean REM-016 share worktree using
`uv run --no-sync`:

1. Focused unit + morale + full checkpoint integration + boundary suite:
   ```bash
   uv run --no-sync pytest \
     tests/unit/simulation/test_aggregation.py \
     tests/unit/simulation/test_force_aggregation.py \
     tests/unit/performance/test_aggregation.py \
     tests/unit/simulation/test_optimization_wiring.py \
     tests/unit/simulation/test_reinforcement_morale_wiring.py \
     tests/unit/morale/ \
     tests/integration/morale/ \
     tests/integration/checkpoint/ \
     tests/integration/runtime/test_runtime_failure_boundaries.py \
     tests/integration/catalog/test_runtime_commander_unit_integrity.py \
     -q --tb=short
   ```
   **Result:** `801 passed in 729.67s (0:12:09)` (0 failed, 0 skipped).
2. Lint check across all touched Python files:
   ```bash
   uv run --no-sync ruff check \
     stochastic_warfare/simulation/aggregation.py \
     stochastic_warfare/simulation/aggregation_state.py \
     stochastic_warfare/simulation/context_checkpoint.py \
     stochastic_warfare/simulation/runtime_context.py \
     stochastic_warfare/simulation/engine.py \
     tests/unit/simulation/test_aggregation.py \
     tests/integration/checkpoint/test_aggregation_roundtrip.py \
     tests/integration/morale/test_state_aggregation.py \
     tests/integration/morale/test_state_ownership.py
   ```
   **Result:** `All checks passed!` (exit 0).
3. Test evidence audit:
   ```bash
   uv run --no-sync python scripts/validate_test_evidence.py
   ```
   **Result:** exit 0 (`583` annotated definitions, `507` scopes, `153`
   `behavioral_oracle`, `376` `structural_only`).
4. Documentation link and MkDocs strict build checks:
   ```bash
   uv run --no-sync python scripts/validate_docs_links.py
   uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-rem016-docs-site
   ```
   **Result:** `validate_docs_links.py` exit 0 (`{"invalid_diagnostic": true,
   "invalid_exit_code": 1, "valid_exit_code": 0}`); `mkdocs build --strict`
   exit 0 (built in `3.31s`).

## Exclusions and residual limitations

- **Not run in this worker slice**: full repository disjoint partitions
  (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`),
  `terrain`, `benchmark-policy`, `validate_scenario_data.py` (no `data/` files
  changed), and frontend checks (no `frontend/` files changed).
- **Intentionally fail-closed uncoordinated owners**: aggregating or
  checkpointing an active aggregate remains fail-closed whenever optional
  per-unit C2/specialized engines hold live per-unit state (`ato_engine` after
  strategic aerial registration, `roe_engine`, `order_execution` /
  `order_records`, `ooda_engine`, `planning_engine`, `comms_engine`,
  `maintenance_engine`, `medical_engine`, `adaptation_engine`,
  `indirect_fire_engine`, `carrier_ops_engine`), when `fog_of_war` /
  `detection_engine` hold active contacts/tracks referencing an outgoing or
  archived constituent ID, or when commander/school/CBRN/space/EW/command
  suites are attached.
- **Shared registry updates deferred to coordinator landing**:
  `docs/remediation-backlog.md`, `docs/devlog/index.md`, and `mkdocs.yml`
  were left untouched per strict worker file ownership.

## Postmortem

### What worked well

- Separating strict schema staging, loadout hydration, proportional attrition,
  supply coordination, and owner validation into `aggregation_state.py` kept
  `aggregation.py` readable and allowed `context_checkpoint.py` and
  `runtime_context.py` to reuse the exact same validation primitives without
  circular imports.
- Writing real production `SimulationRuntimeFactory` + `SimulationEngine`
  continuation tests immediately caught three genuine integration edge cases
  that pure unit tests would have missed:
  1. JSON `list` vs `tuple` mismatch inside archived `unit_state` snapshots
     after `set_state(json.loads(json.dumps(get_state())))` (resolved by
     returning canonical `staged.get_state()` from
     `stage_constituent_unit_state`).
  2. Flat vs nested key layout in `MovementDiagnostics` `recent_observations`
     during real moving strategic ticks (resolved by reading/renumbering flat
     `engine_tick` and `ordinal` keys directly).
  3. `LogisticsRuntime` boundary-position validation when units move during a
     `STRATEGIC` or `OPERATIONAL` tick prior to aggregation/disaggregation, and
     approaching proxies crossing `disaggregate_distance_m` during `OPERATIONAL`
     closing ticks (resolved by noting movement activity before aggregation and
     running `check_disaggregation_triggers` at `OPERATIONAL` before
     `detect_engagements`).

### What to watch in future waves

- Any future remediation that coordinates additional per-unit owners
  (`ato_engine`, `order_execution`, `indirect_fire_engine`, `commander_engine`,
  `prisoner_engine`, concealment state) with force aggregation must add explicit
  atomic staging/rollback hooks and move the owner from the fail-closed sets in
  `aggregation_state.py` rather than weakening the empty-only guard.
- When `docs/remediation-backlog.md` and `docs/devlog/index.md` are updated on
  landing, REM-016 should be marked **Closed** with `D=Yes, L=Yes, W=Yes,
  E=Yes, X=Yes, O=Yes, P=Yes` and linked to
  `devlog/rem-016-aggregation-roundtrip.md#postmortem`.
