# Armored Thermal Fire Control and Tactical Heading Fidelity (Phase 134 / REM-047)

**Status:** Implemented in Phase 134 (causal engagement-fidelity repairs landed; frozen point-mass study-scope split documented in devlog)

**Owner:** Phase 134 / REM-047

## Purpose and scope

A deterministic production-path trace of `data/scenarios/73_easting/scenario.yaml`
on base commit `19db311` (`seed=11700`, `max_ticks=276`, `1,380.0 s`) established
two distinct root causes for the 0-contact, 0-engagement, 0-destruction
right-censored timeout observed under `800 m` sandstorm visibility:

1. **Missing thermal fire-control optics in modern U.S. armored unit catalogs**:
   `data/units/armor/m1a1_abrams.yaml` (`unit_type: m1a1`) and
   `data/units/infantry/m3a2_bradley.yaml` (`unit_type: m3a2_bradley`) authored
   only `AN/VVS-2 Commander Viewer` (`vvs2_commander_viewer`, passive image
   intensifier `SensorType.NVG`, `1,000 m` max range, `10 deg` FOV,
   `CONTACT_SEARCH_ONLY`), capped by optical `visibility_m = 800 m` and night
   illumination to `~452 m`. Neither unit carried its primary stabilized FLIR
   gunner thermal sight or Phase 129 weapon-mount/director topology.
2. **Stale unit heading during tactical battle movement**:
   `stochastic_warfare/simulation/battle_movement_executor.py` committed
   horizontal position updates (`u.position = committed_position`) without
   updating `u.heading`, unlike `CampaignManager` (`campaign.py`), which updates
   `unit.heading = math.atan2(dx, dy) % (2.0 * math.pi)`. Because
   `BattleManager._targeting_sensor_in_fov`, FOW detection scans, and firing-arc
   checks evaluate narrow-FOV sensors relative to `unit.heading`, any unit
   advancing east (`90 deg`), south (`180 deg`), or west (`270 deg`) retained
   its default `0.0 rad` (due north) heading permanently. Consequently, even
   with a `4,000 m / 40 deg` thermal sight authored, advancing M1A1 and M3A2
   vehicles remained permanently blind to eastern targets (`90 deg > 20 deg`).

In addition, static opposing formations in `data/scenarios/73_easting/scenario.yaml`
omitted explicit initial `heading` overrides (`UnitInstanceOverrides.heading`),
leaving stationary Iraqi defenders (`hold_position: true`) pointed due north
(`0.0 rad`) parallel to the battle line rather than west (`3*pi/2 rad`) toward
the approaching U.S. troop, and leaving U.S. vehicles pointed due north at tick 0.

The trace also verified that `BattleManager._targeting_sensor_range`,
`BattleEngagementExecutor`, and `DetectionEngine` already bypass optical
`visibility_m` for `SensorType.THERMAL` (`_WEATHER_BYPASS_TYPES`), computing
thermal reach from `sensor.effective_range`, `thermal_modifier`,
`nonvisual_concealment`, and thermal obscurant opacity without erroneously
clamping FLIR optics to visual `visibility_m`.

This specification defines the minimal, authoritative data and runtime contract
repairs at their owning production boundaries.

## Requirements

### 1. M1A1 Abrams thermal fire-control topology (`data/units/armor/m1a1_abrams.yaml`)

- Assign explicit Phase 129 `mount_id` values to every live weapon attachment:
  - `"M256 120mm Smoothbore"` -> `mount_id: "main_gun_120mm"`
  - `"M2HB .50 Cal"` -> `mount_id: "commander_hmg_50cal"`
- Author `"GPS Thermal Imaging System (TIS)"` (`category: SENSOR`,
  `weight_kg: 55.0`, `reliability: 0.92`) with:
  - `director_id: "gps_tis_gunner_sight"`
  - `directed_mount_ids: ["main_gun_120mm"]`
- Retain `"AN/VVS-2 Commander Viewer"` as `NIGHT_VISION` (`CONTACT_SEARCH_ONLY`,
  without director topology fields).
- Physical isolation: `"GPS Thermal Imaging System (TIS)"` must direct
  `"main_gun_120mm"` only and must never direct `"commander_hmg_50cal"`.

### 2. M3A2 Bradley thermal fire-control topology (`data/units/infantry/m3a2_bradley.yaml`)

- Assign explicit Phase 129 `mount_id` values to every live weapon attachment
  while preserving carried-store semantics (no `mount_id` on carried stores):
  - `"M242 25mm Chain Gun"` -> `mount_id: "main_autocannon_25mm"`
  - `"BGM-71 TOW-2 Launcher"` -> `mount_id: "atgm_tow2_launcher"`
  - `"TOW-2 ATGM"` -> carried `STORE` attached to `tow2_atgm` (no `mount_id`)
  - `"M240C 7.62mm Coaxial"` -> `mount_id: "coax_mg_762mm"`
- Author `"ISU Thermal Sight"` (`category: SENSOR`, `weight_kg: 50.0`,
  `reliability: 0.90`) with:
  - `director_id: "isu_gunner_sight"`
  - `directed_mount_ids: ["main_autocannon_25mm", "atgm_tow2_launcher"]`
- Retain `"AN/VVS-2 Commander Viewer"` as `NIGHT_VISION` (`CONTACT_SEARCH_ONLY`,
  without director topology fields).
- Physical isolation: `"ISU Thermal Sight"` must direct `"main_autocannon_25mm"`
  and `"atgm_tow2_launcher"` only and must never direct `"coax_mg_762mm"`.

### 3. Production equipment mapping (`stochastic_warfare/simulation/equipment_mappings.py`)

- Register `"GPS Thermal Imaging System (TIS)"` and `"ISU Thermal Sight"` as
  `FUNCTIONAL_ANALOGUE` sensor mappings targeting `thermal_sight`
  (`SensorType.THERMAL`, `SignatureDomain.THERMAL`,
  `SensorModeledRole.GROUND_THERMAL_TARGETING`,
  `compatible_weapon_roles=(GROUND_DIRECT_FIRE, ANTI_ARMOR)`,
  `modeled_max_range_m=4_000.0`, `modeled_fov_deg=40.0`).
- Bind per-equipment Tier 1 official U.S. Army URLs in
  `_SENSOR_FUNCTIONAL_SOURCE_OVERRIDE_DECLARATIONS` and keep
  `scripts/validate_scenario_data.py` clean with zero errors and zero warnings.

### 4. Tactical movement heading update (`stochastic_warfare/simulation/battle_movement_executor.py`)

- When `BattleMovementExecutor.execute(...)` commits a position change
  `committed_position = owner.movement_committer(u, proposed_position)` with
  horizontal displacement
  `math.hypot(committed_position.easting - pre_position.easting, committed_position.northing - pre_position.northing) > MOVEMENT_EPSILON_M`:
  - Update `u.heading` to
    `math.atan2(actual_dx, actual_dy) % (2.0 * math.pi)` (ENU azimuth in
    radians, `[0, 2*pi)`, `0` = north, `pi/2` = east, `pi` = south,
    `3*pi/2` = west), matching `CampaignManager`.
- Negative/invariant rule: units that do not achieve horizontal movement above
  `MOVEMENT_EPSILON_M` (`AUTHORED_HOLD`, `DEFENSIVE_HOLD`, `EMPLACED_HOLD`,
  `ENGINE_WEAPON_STANDOFF`, `RESOURCE_BLOCKED`, `RESERVE_OR_UNRELEASED`,
  `NO_TARGET`, or `ZERO_PROGRESS`) must retain their exact prior `u.heading`
  unchanged.
- Updating `u.heading` must consume zero RNG draws and use only deterministic
  ENU coordinates.

### 5. Initial formation orientation (`data/scenarios/73_easting/scenario.yaml`)

- Author explicit initial `heading` overrides via the existing typed
  `UnitInstanceOverrides.heading` schema (matching `ins_hanit_2006/scenario.yaml`):
  - Blue units (`m1a1`, `m3a2_bradley`): `heading: 1.5707963267948966` (`pi/2`, east)
  - Red units (`t72m`, `bmp1`, `bmp2`): `heading: 4.71238898038469` (`3*pi/2`, west)
- Do **not** alter `blue_start_x`, `red_start_x`, `advance_speed_mps`,
  `victory_conditions`, `calibration_overrides`, `weather_conditions`, or
  existing metadata sections.

## Acceptance criteria

1. `scripts/validate_scenario_data.py` passes with `0` errors, `0` warnings,
   `444/444` covered mapping keys, and `0` claim-ledger deficits.
2. Production `RuntimeLoadoutBuilder` and `SimulationRuntimeFactory` load
   `m1a1` and `m3a2_bradley` with their authored thermal directors, enforce
   Phase 129 mount isolation, and reject firing beyond visual `visibility_m`
   when the thermal director is offline.
3. Advancing units in `BattleMovementExecutor` update `u.heading` along their
   ENU motion vector so narrow-FOV sensors acquire targets ahead, whereas
   stationary/holding units retain their authored heading unchanged.
4. `73_easting` on seed `11700` through `SimulationRuntimeFactory ->
   PreparedScenario.build -> RuntimeSession` acquires Red through the `800 m`
   sandstorm via `thermal_sight`, executes direct-fire engagements, inflicts
   real Iraqi armored destructions with zero U.S. vehicle losses, and reaches a
   natural terminal `force_destroyed` blue victory (with a negative control
   proving thermal sights are causally necessary).
5. Same-seed replay is exact and v119 (`_CHECKPOINT_VERSION == 119`) fresh and
   in-place checkpoint/restore continuations match uninterrupted control
   including unit `heading`, targeting decisions, events, and RNG state.
6. The unchanged frozen 20-seed study (`73_easting_phase117.yaml`, seeds
   `11700..11719`) is re-executed through the production backtest CLI and
   checked on artifact reload; affected catalog scenarios are compared against
   the clean `19db311` seed-42 baseline with every semantic delta explained.

## Non-goals

- Modifying `73_easting_phase117.yaml`,
  widening study gates, changing seeds, adding a timer, or tuning weapon,
  sensor, morale, damage, or victory-threshold parameters to chase a target
  loss count or duration.
- Changing `_CHECKPOINT_VERSION` (`119`) or altering `api/` / `frontend/` schemas.
- Modifying guerrilla/concealment modules (`combat/unconventional.py`,
  `terrain/population.py`, `battle_engagement_executor.py`).
- Editing `m1a2.yaml` or other unrelated unit definitions outside the 73 Easting
  force roster.

## Interfaces and dependencies

- **Data inputs**: `data/units/armor/m1a1_abrams.yaml`,
  `data/units/infantry/m3a2_bradley.yaml`,
  `data/scenarios/73_easting/scenario.yaml`, `data/sensors/thermal_sight.yaml`.
- **Loadout boundary**: `stochastic_warfare/simulation/equipment_mappings.py` ->
  `RuntimeLoadoutBuilder` -> `ScenarioLoader` -> `SimulationRuntimeFactory`.
- **Tactical movement & targeting boundary**:
  `BattleMovementExecutor.execute(...)` -> `Unit.heading` ->
  `BattleManager._targeting_sensor_in_fov(...)` / FOW detection scan / firing
  arc checks.

## Production trace

| Stage | Status | Owner / Boundary |
|---|---|---|
| Declared | Required | `EquipmentEntry`, `UnitInstanceOverrides.heading`, `EQUIPMENT_MAPPING_REGISTRY` |
| Loaded | Required | `UnitLoader`, `RuntimeLoadoutBuilder`, `ScenarioLoader`, `SimulationRuntimeFactory` |
| Wired | Required | `BattleMovementExecutor.execute`, `BattleManager._targeting_sensor_in_fov`, `BattleManager._targeting_fire_control` |
| Enabled | Required | Operational vs offline thermal director control; moving vs holding heading control (no new optional feature flag) |
| Exercised | Required | Production `SimulationRuntimeFactory -> RuntimeSession` tests on `73_easting` and focused armored vignettes |
| Outcome-affecting | Required | Transforms `73_easting` from 0-contact/0-kill timeout to thermal-range armored engagement; negative control reverts to visibility-limited behavior |
| Persisted/exposed | Required | `Unit.get_state()` / `set_state()` persists `heading`, `EquipmentResolution.topology()` persists mount/director bindings within v119 checkpoint |

## State and persistence

- `Unit.heading` is already serialized and restored in
  `stochastic_warfare/entities/base.py` (`get_state()` / `set_state()`).
- Authored `mount_id`, `director_id`, and `directed_mount_ids` are already
  covered by `RuntimeLoadouts.topology()`, `RuntimeLoadoutBuilder.fingerprint()`,
  and v119 checkpoint validation (`context_checkpoint.py`).
- No new state keys or checkpoint version increments are required
  (`_CHECKPOINT_VERSION == 119`).

## Configuration and failures

- Invalid `mount_id`, `director_id`, `directed_mount_ids`, or `heading` values
  are rejected fail-closed at Pydantic model validation (`extra="forbid"`) and
  `RuntimeLoadoutBuilder` preflight.
- Carried store `"TOW-2 ATGM"` must remain without `mount_id` (enforced by
  `RuntimeLoadoutBuilder` preflight).
- Offline thermal sights degrade gracefully to remaining operational sensors
  (`AN/VVS-2`) and direct visual limits without cross-binding to unauthorized
  directors.

## Stochastic and military basis

- **RNG**: Zero new RNG streams or draws are added; thermal targeting and
  tactical heading updates are deterministic functions of ENU positions,
  environment state, and equipment operational state.
- **Military technical references (Tier 1)**:
  - U.S. Army *TM 9-2350-264-10, Operator's Manual for Tank, Combat, Full-Tracked:
    120-mm Gun, M1A1* and *ATP 3-20.15, Tank Platoon*
    (<https://rdl.train.army.mil/catalog-ws/view/100.ATSC/2F4F8430-78F6-459A-A9A5-DFC8E73007E0-1356018579249/atp3_20x15.pdf>):
    M1A1 Gunner's Primary Sight (GPS) incorporates a stabilized 1st-generation
    FLIR Thermal Imaging System (TIS) and laser rangefinder directing the M256
    120 mm main gun through dust, smoke, and darkness.
  - U.S. Army *TM 9-2350-284-10, Operator's Manual for Fighting Vehicle,
    Cavalry, M3A2*, *FM 23-1, Bradley Gunnery*, U.S. Army Aviation and Missile
    Command TOW history (<https://history.redstone.army.mil/miss-tow.html>), and
    U.S. Army BFV optics guidance
    (<https://www.army.mil/article/235560/three_bfv_mishaps_a_common_theme>):
    M3A2 Integrated Sight Unit (ISU) integrates 1st-generation FLIR thermal
    optics and the TOW infrared missile tracker to direct both the M242 25 mm
    chain gun and the BGM-71 TOW-2 launcher out to 3,750 m.

## Verification plan

- Failing production-RED behavioral tests in
  `tests/integration/targeting/test_73_easting_engagement_fidelity.py` executed
  before any implementation edits.
- Strict data validation (`scripts/validate_scenario_data.py`), full scenario
  load (`tests/validation/test_phase_30_scenarios.py::TestScenarioFullLoad`),
  and focused loadout/targeting/checkpoint/determinism suites.
- Unchanged frozen 20-seed execution through the production backtest runner
  with artifact reload verification.
- Clean-baseline vs post-fix seed-42 scenario comparisons via
  `scripts/evaluate_scenarios.py` across `73_easting` and all affected catalog
  scenarios (`suwalki_gap`, `korean_peninsula`, `golan_campaign`,
  `coin_campaign`, `calibration_air_ground`, `test_scenario`, `taiwan_strait`,
  `bekaa_valley_1982`, `debecka_pass`).

## Open decisions and tracked structural limits

- `data/scenarios/73_easting/scenario.yaml` retains `force_destroyed`
  `threshold: 0.4` (`20/50` Red units) and a single-line Red deployment at
  `x = 5,900 m`. Even with authoritative thermal sights and tactical heading
  updates eliminating the 0-event failure, `threshold: 0.4` terminates the
  engagement upon 20+ Red destructions before 44/50 (`28` T-72M + `16` BMP) can
  accumulate, and the frozen study's zero-width 4-dimensional point-mass gate
  across 20/20 independent seeds cannot be met by a non-degenerate stochastic
  engine without fabricated determinism. Any future study-scope split or
  re-authored echeloned engagement plan remains a separate explicitly approved
  work item rather than a gate weakening in Phase 134.
