# Phase 129 - Authored Weapon-Mount and Director Topology (REM-042)

**Status:** Complete (awaiting coordinator landing in shared registries)

**Base revision:** `df8f34b`

## Problem statement

Prior to Phase 129, Phase 115's tactical targeting contract bound local
fire-control sensors (`SensorTargetingClass.LOCAL_FIRE_CONTROL`) to live weapon
attachments strictly by modeled role compatibility across the entire unit
(`compatible_weapon_source_indexes` role-wide fallback). Because unit catalog
YAML definitions carried no authored physical weapon-mount or fire-control
director topology, any sensor on a unit could legally direct any other weapon
attachment on the same unit whose modeled role was compatible—even when the
real-world systems were physically separate or uncoupled.

### Pre-fix RED evidence on `df8f34b`

Production `SimulationRuntimeFactory` -> `RuntimeSession` -> `BattleManager`
probes captured on clean `df8f34b` before any Phase 129 edits demonstrated five
concrete cross-binding defects on real catalog units:

1. **`modern/iowa_bb` (4,000 m, Mk 38 GFCS offline)**: 16-inch/50 Mk 7 main
   battery (`weapon_idx=0`) illegally bound to `Mk 37 GFCS with Mk 25 Fire
   Control Radar` (`fc_idx=9`, 5-inch/38 secondary director) ->
   `engagement_solution_valid=True`.
2. **`modern/us_m2a3_bradley` (2,500 m, 400 m visibility, IBAS + M242
   offline)**: `BGM-71 TOW-2 Launcher` (`weapon_idx=1`) illegally bound to
   `CIV Commander's Independent Viewer` (`fc_idx=4`, which lacks the IBAS TOW
   IR missile tracker) -> `engagement_solution_valid=True`.
3. **`modern/idf_egoz_team` (1,500 m, 400 m visibility, Javelin CLU sight
   offline)**: `FGM-148 Javelin CLU` (`weapon_idx=3`) illegally bound to
   handheld `Elbit MARS Thermal Viewer` (`fc_idx=7`) ->
   `engagement_solution_valid=True`.
4. **`ww2/iowa_bb` (4,000 m, 16-inch/50 offline)**: `5-inch/38 Mk 12 Gun`
   (`weapon_idx=1`) illegally bound to `Mk 13 Fire Control Radar` (`fc_idx=7`,
   Mk 38 main-battery director radar) -> `engagement_solution_valid=True`.
5. **`ww2/shokaku_cv` (2,000 m vs P-51D, Type 89 12.7 cm offline)**: `Type 96
   25mm Triple Mount` (`weapon_idx=1`) illegally bound to `Type 94 High-Angle
   Optical Director` (`fc_idx=4`, heavy-AA 12.7 cm director) ->
   `engagement_solution_valid=True`.

## Military and technical research basis (`$research-military`)

All 184 unit catalog definitions across all five eras (`modern`,
`ancient_medieval`, `napoleonic`, `ww1`, `ww2`) were audited; exactly **69
units** (`47` modern, `5` WW1, `17` WW2) carry at least one
`LOCAL_FIRE_CONTROL` sensor. Every authored mount/director binding and every
explicit zero-mount classification (`directed_mount_ids: []` with
`director_binding_reason`) is grounded in traceable technical sources:

- **U.S. Navy Iowa-class gun fire control (WW2 and 1980s modernized)**:
  U.S. Navy Bureau of Ordnance *OP 1140, Director Mark 38* and *OP 1112,
  Gun Fire Control System Mark 37* establish complete separation between the
  Mk 38 GFCS + Mk 13 radar (main 16-inch/50 battery only) and the Mk 37 GFCS +
  Mk 25/Mk 4 radar (secondary 5-inch/38 battery only). On `modern/iowa_bb`,
  `mk38_gfcs` directs `["main_battery_16in"]` and `mk37_gfcs` directs
  `["secondary_battery_5in"]`; on `ww2/iowa_bb`, both `mk38_optical_director`
  and `mk13_fc_radar` direct `["main_battery_16in"]` only, leaving 5-inch/38
  without a main-battery cross-bind.
- **Imperial Japanese Navy heavy-AA vs light-AA directors (`ww2/shokaku_cv`)**:
  U.S. Naval Technical Mission to Japan *Report O-30, Japanese Anti-Aircraft
  Fire Control* and *O-47(N)-2, Naval Guns and Mounts* confirm that the Type 94
  High-Angle Director directed the Type 89 12.7 cm heavy-AA mounts exclusively,
  while Type 96 25 mm triple mounts used separate Type 95 local directors.
  `type94_ha_director` therefore directs `["heavy_aa_127mm"]` only.
- **WW1 dreadnought and battlecruiser rangefinders (`ww1/iron_duke_bb`,
  `ww1/invincible_bc`, `ww1/konig_bb`)**:
  Royal Navy *ADM 186/205, Gunnery Pocket Book* / Dreadnought Project director
  documentation and Kaiserliche Marine Zeiss *Entfernungsmesser* records
  document that main-battery optical directors/rangefinders controlled main
  turrets (`13.5-inch`, `12-inch`, `30.5 cm`) while secondary casemates fired
  under local battery control. Each WW1 capital ship's main-battery rangefinder
  directs its authored main-battery mount only.
- **M2A3 Bradley IBAS vs CIV (`modern/us_m2a3_bradley`)**:
  U.S. Army *TM 9-2350-294-10, Operator's Manual for Fighting Vehicle,
  Infantry, M2A3* specifies that the Improved Bradley Acquisition System (IBAS)
  houses the TOW-2 IR flare tracker and directs both the M242 25 mm autocannon
  and the BGM-71 TOW-2 launcher, whereas the Commander's Independent Viewer
  (CIV) can slew/engage the M242 25 mm gun in hunter-killer override but cannot
  guide TOW-2 missiles. Accordingly, `ibas_gunner_sight` directs
  `["main_autocannon_25mm", "atgm_tow2_launcher"]` while `civ_commander_sight`
  directs `["main_autocannon_25mm"]` only.
- **M1A2 SEP hunter-killer FCS (`modern/us_m1a2_sep`)**:
  U.S. Army *ATP 3-20.15, Tank Platoon* documents that both the Gunner's
  Primary Sight (GPS) and the Commander's Independent Thermal Viewer (CITV)
  can engage the M256 120 mm main gun in commander override.
- **BMP-2 gunner sight vs Konkurs ATGM (`modern/bmp2`)**:
  Soviet/Russian BMP-2 technical manual (*Boyevaya Mashina Pekhoty BMP-2,
  Tekhnicheskoye Opisaniye*) specifies that the BPK-2-42 gunner sight directs
  the 2A42 30 mm autocannon while the roof-mounted 9M113 Konkurs launcher uses
  its dedicated 9Sh119M1 optical tracker; `sight_bpk2_42` directs
  `["main_autocannon_30mm"]` only.
- **Multi-role strike and gunship fire control (`modern/f15e`, `modern/ac130h`,
  `modern/ac130u`, `modern/f14b`, `modern/fa18c`, `modern/ea18g`,
  `modern/av8b`, `ww2/b17g`)**:
  - USAF *TO 1F-15E-1* / Boeing AN/APG-70 & AN/AAQ-14 LANTIRN descriptions:
    `apg70_radar` directs air-to-air missiles, Maverick, and the M61A1 cannon
    (`["aam_aim7m", "aam_aim9l", "agm_agm65", "gun_m61a1_20mm"]`), while
    `aaq14_lantirn` directs air-to-ground precision ordnance (`["agm_agm65"]`)
    only and never air-to-air missiles.
  - USAF *AFTTP 3-1.AC-130* / MIL-STD-1553B fire-control computer architecture:
    the centralized FLIR/EO fire-control sensor slaves all side-firing guns on
    `ac130h` and `ac130u`.
  - **Explicitly classified non-directing / unmodeled-ordnance sights (10
    entries across all 184 units)** with mandatory `director_binding_reason`:
    - `modern/idf_egoz_team` (`mars_thermal_viewer`): handheld reconnaissance
      thermal viewer not coupled to Javelin CLU or rifles.
    - `modern/iraqi_mtlb` (`tnpo170a_driver_periscope`): hull driver vision
      block not coupled to the right-front PKT machine-gun turret.
    - `modern/ea18g` (`apg79_radar`): catalog EW loadout carries jamming pods
      with no modeled offensive weapon attachments.
    - `modern/f14b` (`aaq14_lantirn`) and `modern/fa18c` (`aaq28_litening`):
      air-to-ground targeting pods with no modeled air-to-ground missile
      attachment in those catalog YAMLs.
    - `ww2/b17g` (`norden_m9b_bombsight`): horizontal optical bombsight (does
      not direct defensive .50 cal turrets; no modeled bomb attachment).
    - `modern/iraqi_2s1_battery`, `modern/iraqi_2s3_battery`,
      `ww2/m1_105mm_battery`, `ww2/sfh18_battery`: indirect-fire / non-runtime
      howitzer sights without direct-fire weapon attachments to direct.

## Implemented contract

### 1. Authoritative YAML schema and unit-definition validation (`entities/loader.py`)

- Added `validate_topology_identifier(value, *, label)` enforcing trimmed,
  non-empty identifiers matching `^[A-Za-z0-9][A-Za-z0-9._-]*$`.
- Extended `EquipmentEntry` (`ConfigDict(extra="forbid")`) with four optional
  typed fields: `mount_id`, `director_id`, `directed_mount_ids`, and
  `director_binding_reason`.
- Enforced category ownership (`mount_id` only on `WEAPON`; director fields
  only on `SENSOR`), mandatory pairing of `director_id` and
  `directed_mount_ids`, duplicate-free `directed_mount_ids`, and exact
  `director_binding_reason` rules (required iff `directed_mount_ids == []`).
- Added `UnitDefinition._validate_mount_director_topology()` enforcing unique
  `mount_id`s, unique `director_id`s, disjoint `mount_id`/`director_id`
  namespaces, and complete same-unit mount references at YAML load time.

### 2. Single production loadout boundary (`loadout_contracts.py`, `runtime_attachments.py`, `loadout_builder.py`)

- Added `_require_topology_id`, `_require_topology_id_tuple`, and
  `_require_source_index_tuple` in `loadout_contracts.py`.
- Extended `WeaponAttachment` with `mount_id`; extended `SensorAttachment`
  with `director_id`, `directed_mount_ids`, `director_binding_reason`,
  `directed_weapon_source_indexes` (canonical alias for
  `compatible_weapon_source_indexes`), and `directs_weapon(weapon)`.
- Extended `EquipmentResolution` and `EquipmentResolution.topology()` with
  `mount_id`, `director_id`, `directed_mount_ids`,
  `directed_weapon_source_indexes`, and `director_binding_reason`, ensuring
  `RuntimeLoadouts.topology()`, `RuntimeLoadouts.topology_fingerprint()`,
  `RuntimeLoadoutBuilder.fingerprint()`, and v119 checkpoint topology checks
  automatically cover all authored mount/director bindings without bumping
  `_CHECKPOINT_VERSION` (`119`).
- Replaced `RuntimeLoadouts.__post_init__()`'s role-wide Cartesian binding
  check with strict authored mount-to-director consistency, domain-intersection
  checks, and `EquipmentResolution` parity validation.
- Added `RuntimeLoadoutBuilder._link_mount_directors()` and preflight checks
  rejecting:
  - `mount_id` on carried stores or non-runtime weapons;
  - director topology on `CONTACT_SEARCH_ONLY` or non-runtime sensors;
  - `LOCAL_FIRE_CONTROL` sensors omitting `director_id`/`directed_mount_ids`;
  - live weapons omitting `mount_id` on any fire-control-equipped unit;
  - role-incompatible or target-domain-disjoint mount bindings.
- Eliminated the role-wide fallback loop in `RuntimeLoadoutBuilder.build()`:
  every resolved director's weapon source indexes come exclusively from its
  preflighted authored `directed_weapon_source_indexes`, independent of
  equipment list order or duplicate equipment names.

### 3. Production targeting, battle revalidation, and checkpoint binding (`tactical_targeting.py`, `battle.py`, `context_checkpoint.py`)

- Added and exported `fire_control_attachment_directs_weapon(...)` in
  `tactical_targeting.py`, checking role/domain policy,
  `sensor_attachment.directs_weapon(weapon_attachment)`, and live sensor
  target-domain support.
- Updated `BattleManager._targeting_fire_control()` and
  `BattleManager._revalidate_tactical_engagement()` in `battle.py` to enforce
  `attachment.directs_weapon(weapon)` and
  `fire_control_attachment_directs_weapon(...)` so an unbound compatible mount
  can never borrow another director on the same unit.
- Updated `context_checkpoint._validate_targeting_decision_live_bindings()` to
  verify authored mount/director authorization atomically on v119 checkpoint
  restore, rejecting forged cross-bound `TacticalTargetingDecision` entries
  before mutating live runtime state.
- Initial forces, scheduled reinforcements, aggregation/disaggregation
  round-trips (`aggregation_state.build_and_apply_constituent_loadouts`), and
  fresh/in-place checkpoint restores all resolve through the same injected
  `RuntimeLoadoutBuilder` with zero RNG draws.

### 4. Catalog authoring and documentation

- Authored complete mount/director topology across all **69**
  fire-control-equipped catalog unit YAMLs (`47` modern in `data/units/`, `5`
  WW1 in `data/eras/ww1/units/`, `17` WW2 in `data/eras/ww2/units/`).
- Updated [`equipment-mapping.md`](../specs/equipment-mapping.md#phase-129-authored-weapon-mount-and-director-topology)
  and [`sensing-aware-tactical-standoff.md`](../specs/sensing-aware-tactical-standoff.md).

## Completion Evidence Matrix

| Gate | Status | Evidence & Locators |
|---|---|---|
| **D** (Data / Schema) | **Yes** | Strict `EquipmentEntry` / `UnitDefinition` mount/director schema in `stochastic_warfare/entities/loader.py`, typed contracts in `stochastic_warfare/simulation/loadout_contracts.py` and `runtime_attachments.py`, and all 69 FCS-bearing unit YAMLs across all 5 eras verified by `scripts/validate_scenario_data.py` (184/184 units, 442/442 keys, 52/52 scenarios, 0 errors, 0 warnings) and `tests/unit/loadout/test_bindings.py::test_equipment_entry_and_unit_definition_reject_malformed_mount_director_topology` + `test_production_catalog_mount_director_topology_is_complete_and_isolated`. |
| **L** (Loader / Construction) | **Yes** | Single production `RuntimeLoadoutBuilder` preflight and zero-name/zero-position resolution proven in `tests/unit/loadout/test_bindings.py::test_builder_preflight_rejects_missing_or_mismatched_mount_director_bindings`, `test_mount_director_resolution_is_invariant_to_equipment_list_order`, `test_builder_resolves_duplicate_names_by_exact_source_identity`, `tests/unit/loadout/test_equipment_mapping.py::test_mount_director_topology_changes_builder_and_runtime_fingerprints`, and across all 52 scenarios through `ScenarioLoader` / `SimulationRuntimeFactory`. |
| **W** (Wiring / Production Loop) | **Yes** | Production `SimulationRuntimeFactory -> PreparedScenario.build -> RuntimeSession -> SimulationEngine -> BattleManager` targeting selection, engagement execution, post-movement revalidation, scheduled reinforcements, and aggregation/disaggregation round-trips consume `directs_weapon()` and `fire_control_attachment_directs_weapon()` (`tests/integration/loadout/test_mount_director_topology.py`). |
| **E** (Enabled vs Disabled Control) | **N/A** | Authored weapon-mount and director topology is a mandatory structural invariant of the production loadout/targeting contract rather than an optional runtime feature flag (same classification as Phase 109 / REM-010 in `docs/specs/equipment-mapping.md`); operational-vs-offline director controls and negative rejection controls prove behavioral isolation instead. |
| **X** (Execution & Behavioral Fidelity) | **Yes** | Real catalog behavioral proofs with observable weapon, ammunition, targeting-decision, and engagement-event differences: `modern/iowa_bb` Mk 38 vs Mk 37 (`test_modern_iowa_bb_cross_director_isolation_and_observable_engagement`), `modern/us_m2a3_bradley` IBAS vs CIV (`test_modern_bradley_civ_directs_25mm_only_and_rejects_tow2_when_ibas_offline`), `modern/idf_egoz_team` Javelin CLU vs handheld MARS (`test_modern_idf_egoz_handheld_mars_never_directs_javelin`), `ww2/iowa_bb` and `ww2/shokaku_cv` (`test_ww2_naval_directors_reject_unbound_secondary_and_light_aa_mounts`), post-movement revalidation (`test_post_movement_revalidation_rejects_disabled_authored_director`), aggregation round-trip (`test_aggregation_roundtrip_preserves_mount_director_topology_and_isolation`), and scheduled reinforcement arrival (`test_scheduled_reinforcement_resolves_mount_director_topology_and_enforces_isolation`). |
| **O** (Observability & Failure Boundaries) | **Yes** | Provenance exposure (`loadout_topology`, `loadout_builder_fingerprint`), strict `PRIVILEGED_ENGINE` vs `SIDE_FOW` boundary with zero enemy director/mount leakage, and byte-identical deterministic replay proven in `tests/integration/loadout/test_mount_director_topology.py::test_mount_director_provenance_fow_exposure_and_deterministic_replay`; fail-closed schema/preflight/attachment/runtime-loadout rejections proven in `tests/unit/loadout/test_bindings.py`. |
| **P** (Persistence / Checkpoint Continuation) | **Yes** | Strict v119 (`_CHECKPOINT_VERSION == 119`) fresh-runtime and in-place byte checkpoint/restore continuation (including pre- and post-checkpoint scheduled reinforcements) matches uninterrupted control byte-for-byte, and tampered `loadout_topology`, tampered `loadout_builder_fingerprint`, and forged cross-bound `TacticalTargetingDecision` entries fail closed atomically without mutating live state (`tests/integration/checkpoint/test_mount_director_continuation.py`). |

## Scenario evaluation (`$evaluate-scenarios`, `--seed 42`)

| Scenario | Baseline (`df8f34b`) | Phase 129 | Classification |
|---|---|---|---|
| `jutland` | OK, 461 ticks, 10 casualties, 26 engagements, `british`/`force_destroyed`, 0 issues | OK, 461 ticks, 10 casualties, 26 engagements, `british`/`force_destroyed`, 0 issues | **UNCHANGED** (main-battery rangefinders direct main batteries as authored; zero semantic diff) |
| `midway` | OK, 5 ticks, 8 casualties, 32 engagements, `usn`/`force_destroyed`, 0 issues | OK, 5 ticks, 8 casualties, 32 engagements, `usn`/`force_destroyed`, 0 issues | **UNCHANGED** (zero semantic diff) |
| `73_easting` | Not captured on `df8f34b` | OK, 360 ticks, 1 casualty, 0 engagements, `blue`/`time_expired`, 0 issues | **POST-FIX OK** (clean production smoke) |
| `bint_jbeil_2006` | Not captured on `df8f34b` | OK, 57 ticks, 73 casualties, 491 engagements, `blue`/`force_destroyed`, 0 issues | **POST-FIX OK** (exercises `idf_egoz_team`, `idf_merkava_mk4`, `hezbollah_atgm_team` with 0 issues) |
| `falklands_san_carlos` | Not captured on `df8f34b` | OK, 624 ticks, 5 casualties, 0 engagements, `blue`/`force_destroyed`, 0 issues | **POST-FIX OK** (clean production naval/air smoke) |

## Review gates

- **`$validate-conventions`**: Verified strict Pydantic (`extra="forbid"`),
  immutable frozen dataclasses/tuples, canonical sorted topology fields,
  zero `print()`, zero wall-clock reads, zero dynamic imports, and zero `ruff`
  violations across all 11 touched Python files.
- **`$audit-determinism`**: Confirmed zero Python `random`, zero module-level
  `np.random`, zero RNG draws during loadout resolution, aggregation round-trip,
  and checkpoint restore (`rng_manager.get_state()` unchanged across round-trip),
  canonical sorted ordering for `directed_mount_ids`,
  `directed_weapon_source_indexes`, and `loadout_topology`, and byte-identical
  multi-tick replay across independent same-seed runs.
- **`$simplify`**: Kept `_CHECKPOINT_VERSION = 119` and public
  `loadouts.__all__` untouched, reused `_require_topology_id` /
  `_require_topology_id_tuple` / `_require_source_index_tuple` across
  `loadout_contracts.py` and `runtime_attachments.py`, and consolidated live
  fire-control binding verification into the single helper
  `fire_control_attachment_directs_weapon(...)` shared by `battle.py` and
  `context_checkpoint.py`.

## Verification commands and results

All commands were executed inside the Phase 129 share worktree using
`uv run --no-sync` (83 files changed: 69 unit YAMLs, 7 production Python files,
4 test files, 3 doc files):

1. Full loadout, targeting, checkpoint, aggregation, entity-loader, and module-boundary pytest run:
   ```bash
   uv run --no-sync pytest \
     tests/unit/loadout/ \
     tests/integration/loadout/ \
     tests/integration/targeting/ \
     tests/integration/checkpoint/test_mount_director_continuation.py \
     tests/integration/checkpoint/test_targeting_continuation.py \
     tests/integration/checkpoint/test_aggregation_roundtrip.py \
     tests/integration/checkpoint/test_catalog_revision.py \
     tests/unit/entities/test_loader.py \
     tests/contracts/serialization/test_loadout_module_boundaries.py \
     tests/unit/checkpoint/test_integrity.py \
     tests/unit/simulation/test_aggregation.py \
     -q --tb=short -o addopts=
   ```
   **Result:** `461 passed in 457.08s (0:07:37)` (0 failed, 0 skipped).
2. Strict catalog and full scenario data validation:
   ```bash
   uv run --no-sync python scripts/validate_scenario_data.py
   ```
   **Result:** `PASSED` (184 units, 442/442 registry keys, 11 constellations,
   3 ASAT weapons, 52 scenarios, 8388/8388 initial units, 0 errors, 0 warnings,
   0 historical-claim deficits).
3. Lint check across all 11 touched Python files:
   ```bash
   uv run --no-sync ruff check \
     stochastic_warfare/entities/loader.py \
     stochastic_warfare/simulation/loadout_contracts.py \
     stochastic_warfare/simulation/runtime_attachments.py \
     stochastic_warfare/simulation/loadout_builder.py \
     stochastic_warfare/simulation/tactical_targeting.py \
     stochastic_warfare/simulation/battle.py \
     stochastic_warfare/simulation/context_checkpoint.py \
     tests/unit/loadout/test_bindings.py \
     tests/unit/loadout/test_equipment_mapping.py \
     tests/integration/loadout/test_mount_director_topology.py \
     tests/integration/checkpoint/test_mount_director_continuation.py
   ```
   **Result:** `All checks passed!` (exit 0).
4. Test-evidence, documentation-link, MkDocs strict build, and whitespace hygiene checks:
   ```bash
   uv run --no-sync python scripts/validate_test_evidence.py
   uv run --no-sync python scripts/validate_docs_links.py
   uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase129-docs-site
   git diff --check df8f34b..HEAD
   ```
   **Result:** `validate_test_evidence.py` exit 0 (`586` annotated definitions,
   `510` scopes, `156` `behavioral_oracle`, `376` `structural_only`);
   `validate_docs_links.py` exit 0; `mkdocs build --strict` exit 0;
   `git diff --check df8f34b..HEAD` exit 0.

## Exclusions and residual limitations

- **Not run in this worker slice**: full disjoint repository pytest partitions
  (`standard`, `api`, `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`),
  `terrain`, `benchmark-policy`, frontend `npm` checks (no `api/` or
  `frontend/` files edited), and multi-seed Monte Carlo backtests.
- **Catalog units without modeled secondary directors**: WW2 `iowa_bb` omits a
  separate Mk 37 secondary director entry and WW2 `shokaku_cv` omits a Type 95
  25 mm director entry in their existing unit YAMLs; Phase 129 does not invent
  unauthored sensor entries to paper over catalog omissions, so secondary
  mounts on those units remain explicitly unbound (`NO_COMPATIBLE_FIRE_CONTROL`
  when main guns are disabled) until any dedicated catalog enrichment adds
  sourced secondary directors.
- **Unmodeled air-to-ground ordnance on `f14b`, `fa18c`, `ww2/b17g`**: their
  targeting pods/bombsights are explicitly classified with
  `directed_mount_ids: []` and traceable `director_binding_reason` strings
  rather than bound to incompatible AA/defensive mounts.
- **Shared registry updates deferred to coordinator landing**:
  `docs/remediation-backlog.md`, `docs/development-phases-block14.md`,
  `docs/devlog/index.md`, and `mkdocs.yml` were left untouched per strict
  worker file ownership.

## Postmortem

### What worked well

- Failing closed at `RuntimeLoadoutBuilder.__init__` before editing any unit
  YAMLs immediately surfaced the exact 69/184 fire-control-equipped catalog
  units across all five eras, guaranteeing zero missed units and zero silent
  fallback paths.
- Carrying `mount_id`, `director_id`, `directed_mount_ids`,
  `directed_weapon_source_indexes`, and `director_binding_reason` directly on
  `WeaponAttachment`, `SensorAttachment`, and `EquipmentResolution.topology()`
  propagated mount/director provenance cleanly into
  `RuntimeLoadoutBuilder.fingerprint()`, `RuntimeLoadouts.topology()`,
  aggregation reconstruction (`aggregation_state.py`), and v119 checkpoint
  validation (`runtime_context.py`) without bumping `_CHECKPOINT_VERSION` or
  widening `TacticalTargetingDecision` wire keys (`api/schemas.py`
  `extra="forbid"`).
- Capturing live pre-fix RED probes on `df8f34b` (`modern/iowa_bb`,
  `modern/us_m2a3_bradley`, `modern/idf_egoz_team`, `ww2/iowa_bb`,
  `ww2/shokaku_cv`) and converting every single one into a production
  behavioral test in `tests/integration/loadout/test_mount_director_topology.py`
  ensured the fix is verified end-to-end through `SimulationEngine` rather than
  unit mocks.

### What to watch in future phases

- Any future unit YAML adding a `LOCAL_FIRE_CONTROL` sensor must author
  `director_id`, `directed_mount_ids` (plus `director_binding_reason` if empty),
  and `mount_id` on all live weapon attachments of that unit; `validate_scenario_data.py`
  enforces this automatically across all eras.
- When `docs/remediation-backlog.md`, `docs/development-phases-block14.md`, and
  `docs/devlog/index.md` are updated on landing, REM-042 / Phase 129 should be
  marked **Closed / Complete** with `D=Yes, L=Yes, W=Yes, E=N/A, X=Yes, O=Yes,
  P=Yes` and linked to `devlog/phase-129.md#postmortem`.
