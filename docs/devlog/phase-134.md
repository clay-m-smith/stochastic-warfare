# Phase 134 - 73 Easting Source-Synchronous Engagement Fidelity (REM-047)

**Status:** Causal engagement-fidelity repairs implemented; honest split disposition proposed for the immutable frozen 4D point-mass gate (awaiting coordinator landing in shared registries)

**Base revision:** `19db311` (`Phase 120: Wire authoritative surrender and POW lifecycle (REM-033)`)

**Specification:** [Armored Thermal Fire Control and Tactical Heading Fidelity](../specs/73-easting-engagement-fidelity.md)

## Objective

Diagnose and repair every genuine, source-backed causal defect causing the
shipped 73 Easting scenario (`data/scenarios/73_easting/scenario.yaml`) to miss
the Eagle Troop engagement signature with 0 contacts, 0 engagements, 0 Iraqi
losses, and 20/20 right-censored timeouts at `1,380.0 s` on `19db311`. Re-run
the **unchanged** frozen 20-seed study
(`data/validation/historical_studies/73_easting_phase117.yaml`, seeds
`11700..11719`) through `SimulationRuntimeFactory` / `scripts/run_historical_backtest.py`
without widening envelopes, tuning physical/morale/damage parameters, changing
victory thresholds, or fabricating determinism.

## Deterministic source-synchronous causal trace on clean `19db311`

Before any edits, seed `11700` was traced tick-by-tick (`ticks 1..276`,
`t = 5.0 s .. 1,380.0 s`) through `SimulationRuntimeFactory.prepare ->
PreparedScenario.build("historical_backtest", seed=11700, max_ticks=276) ->
RuntimeSession.step()` on clean `19db311`:

- **Deployment and motion**: Blue (`9 x m1a1`, `12 x m3a2_bradley`) deployed at
  `x = 100.0 m`, `y = [1475, 2475] m`; Red (`30 x t72m`, `16 x bmp1`,
  `4 x bmp2`) deployed at `x = 5900.0 m`, `y = [750, 3200] m` (`5,800.0 m`
  separation). Blue advanced east at `2.5 m/s` (`12.5 m/tick`), reaching
  `x = [3545, 3550] m` at `t = 1,380.0 s` (`min_dist = 2,350.1 m`,
  `mean_dist = 2,489.7 m`). Red held position (`hold_position: true`).
- **Environment and visibility**: `calibration.visibility_m = 800.0 m`,
  `date = 1991-02-26T16:18:00Z` (`lat=30.0, lon=47.0`),
  `night_visual = 0.2`, `nvg_visual = 0.565`, `thermal_modifier = 0.90`
  (`0.6 * 1.5`), `enable_fog_of_war = False`,
  `enable_sensing_aware_standoff = True`.
- **Targeting, contacts, and events across all 276 ticks**: Every unit on both
  sides emitted `disposition=NO_CONTACT`, `contact_source=NONE`,
  `fire_control_source=NONE` on every tick `1..276`, recording `0` engagements,
  `0` hits, `0` destructions (`Blue=0/21`, `T-72M=0/30`, `BMP=0/20`), and only
  background `MoraleStateChangeEvent` transitions.

### Root causes identified in exact causal order

1. **Defect 1 — Missing authoritative thermal gunner sights & Phase 129
   mount/director topology on `m1a1` and `m3a2_bradley`**:
   - `data/units/armor/m1a1_abrams.yaml` and
     `data/units/infantry/m3a2_bradley.yaml` authored only
     `AN/VVS-2 Commander Viewer` (`vvs2_commander_viewer`, `SensorType.NVG`,
     `1,000 m`, `10 deg` FOV, `CONTACT_SEARCH_ONLY`), capped by `visibility_m =
     800 m` and `nvg_visual = 0.565` to `~452 m` reach (with `direct_visual`
     capped at `800 * 0.2 = 160 m`). Neither carried its stabilized FLIR thermal
     gunner sight, contradicting both real M1A1/M3A2 equipment and the
     scenario's own comment (`before M1A1 thermals detect at 4km`).
   - Iraqi units already carried authentic non-thermal sights (`t72m`:
     `TPN-3-49` active-IR `800 m` -> `~452 m`; `bmp1`: `1PN22M1` passive night
     `400 m` -> `~226 m`; `bmp2`: `BPK-2-42` visual capped by `800 m` / night ->
     `~160 m`).
2. **Defect 2 — Tactical movement never updated `unit.heading` (latent engine
   bug)**:
   - `stochastic_warfare/simulation/battle_movement_executor.py` mutated
     `u.position` without updating `u.heading`, unlike
     `CampaignManager` (`campaign.py:1465-1470`), which sets
     `unit.heading = math.atan2(dx, dy) % (2.0 * math.pi)`.
   - Because `BattleManager._targeting_sensor_in_fov`, FOW detection scans, and
     firing-arc checks measure boresight relative to `unit.heading`, every Blue
     vehicle advancing east (`90 deg`) retained `heading = 0.0 rad` (due north)
     forever. An in-memory causal ablation on seed `11700` proved that adding
     `4,000 m / 40 deg` thermal sights *without* fixing tactical heading still
     produced **0 contacts, 0 engagements, and 0 kills** (`90 deg > 20 deg`
     half-FOV).
3. **Defect 3 — Unoriented initial formation headings in
   `data/scenarios/73_easting/scenario.yaml`**:
   - Stationary holding defenders (`red`, `hold_position: true`) never move and
     therefore stayed oriented due north (`0.0 rad`) parallel to the battle line
     rather than west (`3*pi/2 rad`) facing Eagle Troop's western approach,
     while Blue began tick 0 oriented north.
4. **Empirical check on thermal-vs-optical visibility (NO engine bug found)**:
   - Inspection and ablation confirmed that `BattleManager._targeting_sensor_range`
     (`battle.py:4945-4951`, `_WEATHER_BYPASS_TYPES`),
     `BattleEngagementExecutor`, and `DetectionEngine` (`detection.py:1442-1454`)
     already allow `SensorType.THERMAL` to bypass optical `visibility_m = 800 m`
     (only `VISUAL` and `NVG` clamp to `visibility_m`), yielding `3,600 m`
     thermal reach (`4,000 m * 0.90`).
5. **Structural scenario-scope vs frozen-study mismatch (non-repairable without
   violating REM-047 constraints)**:
   - `data/scenarios/73_easting/scenario.yaml` places all 50 Red vehicles on a
     single exposed north-south line at `x = 5900 m` (rather than staggered in
     depth across the 3 km 70-to-73 Easting zone) and declares
     `victory_conditions: force_destroyed threshold: 0.4` (`0.4 * 50 = 20` Red
     vehicles). Once Eagle Troop enters `3,600 m` thermal range at `t = 890 s`,
     Blue's 9 M1A1s and 12 M3A2 Bradleys destroy 20–23 Iraqi armored vehicles in
     20–30 s (`t = 910–920 s`) with 0 U.S. losses and terminate naturally on
     `force_destroyed`. While `threshold: 0.4` remains authored (REM-047 forbids
     altering victory thresholds merely to chase 23 minutes or 44 losses),
     reaching `28 T-72M + 16 BMP = 44/50 (88%)` is mathematically impossible.
   - Independently, the frozen study
     (`data/validation/historical_studies/73_easting_phase117.yaml`) requires a
     zero-width 4-dimensional exact integer+second point-mass
     `(28, 16, 0, 1380.0)` with `confidence = 0.95` and
     `minimum_joint_coverage = 0.80` across 20 independent seeds. Exact
     Clopper-Pearson 95% lower bounds are `0.7839 < 0.80` for `19/20` and
     `0.8609 >= 0.80` for `20/20`, requiring **20/20** exact simultaneous hits.
     For any non-degenerate stochastic combat model (`sd > 0`),
     `P(exact 4D point-mass)^20 << 10^-20`; satisfying it would require scripted
     deterministic casualties and an unconditional 1,380 s timer, which
     `CODEX.md` and `REM-047` explicitly prohibit.

## Authoritative military & technical sources (`$research-military`)

| System / Claim | Tier | Citation & Link | Modeling Implication |
|---|---|---|---|
| M1A1 Abrams Gunner's Primary Sight / Thermal Imaging System (GPS/TIS) | Tier 1 | U.S. Army *TM 9-2350-264-10, Operator's Manual for Tank, Combat, Full-Tracked: 120-mm Gun, M1A1*; U.S. Army *ATP 3-20.15, Tank Platoon* (<https://rdl.train.army.mil/catalog-ws/view/100.ATSC/2F4F8430-78F6-459A-A9A5-DFC8E73007E0-1356018579249/atp3_20x15.pdf>) | Author `"GPS Thermal Imaging System (TIS)"` mapped to `thermal_sight` (`GROUND_THERMAL_TARGETING`, `4,000 m`, `40 deg`), `director_id: "gps_tis_gunner_sight"`, `directed_mount_ids: ["main_gun_120mm"]` (never directs commander's pintle M2HB `.50` cal). Note: `AN/VSG-2` was the M60A3 TTS, not the M1A1 GPS/TIS. |
| M3A2 Bradley Integrated Sight Unit (ISU) FLIR & TOW IR Tracker | Tier 1 | U.S. Army *TM 9-2350-284-10, Operator's Manual for Fighting Vehicle, Cavalry, M3A2*; *FM 23-1, Bradley Gunnery*; U.S. Army Aviation & Missile Command TOW History (<https://history.redstone.army.mil/miss-tow.html>); U.S. Army BFV optics reference (<https://www.army.mil/article/235560/three_bfv_mishaps_a_common_theme>) | Author `"ISU Thermal Sight"` mapped to `thermal_sight` (`GROUND_THERMAL_TARGETING`, `4,000 m`, `40 deg`), `director_id: "isu_gunner_sight"`, `directed_mount_ids: ["main_autocannon_25mm", "atgm_tow2_launcher"]` (never directs `coax_mg_762mm`; preserves `"TOW-2 ATGM"` carried `STORE` without `mount_id`). |
| Eagle Troop action at 73 Easting (26 Feb 1991) | Tier 1 / 2 | Stephen A. Bourque, *Jayhawk! The VII Corps in the Persian Gulf War* (U.S. Army CMH Pub 70-73-1); HQDA *ARMOR*, PB 17-15-4, Oct–Dec 2015, p. 98 (<https://www.benning.army.mil/armor/eARMOR/content/issues/2015/OCT_DEC/ARMOR_October-December2015Edition.pdf>); Capt. H.R. McMaster, Eagle Troop AAR | Confirms M1A1/M3A2 FLIR thermal sights penetrated the shamal sandstorm far beyond Iraqi non-thermal optics, Eagle Troop oriented east across 70–73 Easting against west-facing Tawakalna positions, and Eagle Troop fought across echeloned positions over ~23 minutes. |

## Production-RED proof (before implementation edits)

Five behavioral production-path tests were written in
`tests/integration/targeting/test_73_easting_engagement_fidelity.py` and run on
clean `19db311` before editing production code or catalog data:

```text
uv run --no-sync pytest tests/integration/targeting/test_73_easting_engagement_fidelity.py -q --tb=short -o addopts=
# 5 failed in 14.26s:
# - test_m1a1_gps_tis_directs_main_gun_only_and_degrades_when_offline: {None} != {'main_gun_120mm', 'commander_hmg_50cal'}
# - test_m3a2_bradley_isu_directs_25mm_and_tow2_preserves_store_and_isolates_coax: {None} != {'main_autocannon_25mm', 'atgm_tow2_launcher', 'coax_mg_762mm'}
# - test_tactical_movement_updates_heading_while_holding_units_preserve_heading: heading stayed 0.0 != pi/2 after moving east 25 m
# - test_73_easting_production_thermal_engagement_and_offline_negative_control: unoriented initial heading / 0 engagements
# - test_73_easting_same_seed_replay_and_v119_fresh_and_inplace_checkpoint_continuation: right-censored timeout (control_end_tick == 0)
```

## Implemented repairs

1. **`data/units/armor/m1a1_abrams.yaml`**: Authored `mount_id`s
   (`main_gun_120mm`, `commander_hmg_50cal`) and `"GPS Thermal Imaging System (TIS)"`
   (`director_id: "gps_tis_gunner_sight"`, `directed_mount_ids: ["main_gun_120mm"]`),
   retaining `"AN/VVS-2 Commander Viewer"` as `CONTACT_SEARCH_ONLY`.
2. **`data/units/infantry/m3a2_bradley.yaml`**: Authored `mount_id`s
   (`main_autocannon_25mm`, `atgm_tow2_launcher`, `coax_mg_762mm`; leaving
   carried store `"TOW-2 ATGM"` without `mount_id`) and `"ISU Thermal Sight"`
   (`director_id: "isu_gunner_sight"`,
   `directed_mount_ids: ["main_autocannon_25mm", "atgm_tow2_launcher"]`),
   retaining `"AN/VVS-2 Commander Viewer"` as `CONTACT_SEARCH_ONLY`.
3. **`stochastic_warfare/simulation/equipment_mappings.py`**: Registered both
   sights under `thermal_sight` / `SensorModeledRole.GROUND_THERMAL_TARGETING`
   (`4,000 m`, `40 deg`) with Tier 1 official U.S. Army per-equipment source
   overrides.
4. **`stochastic_warfare/simulation/battle_movement_executor.py`**: Updated
   `u.heading` to `math.atan2(actual_dx, actual_dy) % (2.0 * math.pi)` whenever
   committed horizontal movement exceeds `MOVEMENT_EPSILON_M`, matching
   `CampaignManager` while preserving stationary/holding unit headings unchanged
   and keeping `_CHECKPOINT_VERSION == 119`.
5. **`data/scenarios/73_easting/scenario.yaml`**: Added explicit opposing
   initial `heading` overrides (`1.5707963267948966` rad east for Blue;
   `4.71238898038469` rad west for Red) via `UnitInstanceOverrides.heading`. No
   positions, speeds, weather, calibration, victory conditions, or
   `documented_outcomes` were modified.
6. **Updated affected tests**:
   - New production behavioral & v119 continuation suite:
     `tests/integration/targeting/test_73_easting_engagement_fidelity.py` (5
     tests).
   - Updated exact catalog/override count assertions:
     `tests/unit/data/test_catalog_validator.py` (`442 -> 444` keys,
     `679 -> 681` entries, `modern 244 -> 246`),
     `tests/unit/loadout/test_bindings.py` (`69 -> 71` FCS units + explicit
     `m1a1` & `m3a2_bradley` assertions),
     `tests/unit/loadout/test_equipment_source_integrity.py` (`57 -> 59`
     reviewed overrides),
     `tests/validation/scenarios/test_catalog_contract.py` (`8390` initial
     units, `1131 -> 1202` verified override fields for +71 `73_easting`
     headings).
   - Updated timing-sensitive movement/multi-battle integration tests affected
     by authentic M1A1 thermals and heading updates:
     `tests/integration/movement/test_runtime_diagnostics.py`
     (`test_campaign_reinforce` closes `battle_0002` before red wave 0002 arrives
     at `t = 10,800 s`),
     `tests/integration/checkpoint/test_battle_topology_continuation.py` and
     `tests/integration/runtime/test_multi_battle_topology.py` (red initial X
     spaced to `9,200 m` / `9,800 m` so both concurrent M1A1-vs-T-72M sectors
     remain active across the 5–6 tick checkpoint/replay window instead of
     terminating on tick 4).

## Unchanged frozen 20-seed backtest comparison (`$backtest`)

Executed via `uv run --no-sync python scripts/run_historical_backtest.py` against
the **unchanged** frozen plan
`data/validation/historical_studies/73_easting_phase117.yaml` (plan SHA-256
`3e70e8de01f565c586a4598b8758c1564e8b0bd0d952fbfbcc24a7c14094c400`, held-out
seeds `11700..11719`, observation boundary `1,380.0 s` / `276` ticks) and
reload-validated via `load_historical_artifact(...)`:

| Metric (Frozen Gate) | Baseline `19db311` (`73-easting-phase134-baseline.json`) | Post-Repair (`73-easting-phase134-postrepair.json`) |
|---|---|---|
| Artifact SHA-256 (reload-validated) | `73edd0dee5bf19b354b2320910a643540fd0d438f03df8cc09ea48b0133e2cff` | `00f1b0c0dbb2b83829929cfedcabc21a41a4786bf19fe41eacaa14bf6f587d62` *(write-frozen Phase 134 tree)* |
| `iraqi_tanks_destroyed` (`[28, 28]`) | `0/20` (`min=0, max=0, mean=0.00`) | `0/20` (`min=18, median=20.0, mean=19.60, max=20, sd=0.60`) |
| `iraqi_personnel_carriers_destroyed` (`[16, 16]`) | `0/20` (`min=0, max=0, mean=0.00`) | `0/20` (`min=1, median=2.0, mean=1.95, max=3, sd=0.69`) |
| `american_vehicles_destroyed` (`[0, 0]`) | `20/20` (`min=0, max=0, mean=0.00`) | `20/20` (`min=0, max=0, mean=0.00`) |
| `natural_action_duration_seconds` (`[1380, 1380]`) | `0/20` (`20/20` right-censored at `1380.0 s`) | `0/20` (`0/20` right-censored; `20/20` natural terminal, `mean=917.50 s`, `median=920.0 s`, `range=910.0–920.0 s`, `sd=4.44 s`) |
| `blue_winner` (diagnostic, `[1, 1]`) | `0/20` (`16 draw, 4 red`, all `max_ticks`) | `20/20` (`20/20` natural `blue / force_destroyed`) |
| Joint successes / 95% LCB / Verdict | `0/20` / `0.0` / `FAIL` | `0/20` / `0.0` / `FAIL` |

**Honest disposition (`docs/remediation-backlog.md:2780-2784`,
`docs/development-phases-block18.md:46-49`):** The causal engagement-fidelity
defects (missing M1A1/M3A2 thermal sights, frozen tactical movement headings,
and unoriented East/West initial headings) are fully repaired: 73 Easting now
achieves `20/20` natural thermal-range armored engagements destroying `20–23`
Iraqi vehicles (`18–20` T-72M + `1–3` BMP) with `0/20` U.S. vehicle losses and
`0/20` right-censored runs. The frozen `73_easting.phase117.v1` study
truthfully remains `FAIL` (and `scenario.73_easting.documented_outcomes` remains
`unsupported`) because (1) the authored scenario's `force_destroyed threshold:
0.4` stops combat at `20/50` Red losses well below `44/50` (`28 + 16`), (2) the
authored single-line Red deployment concentrates combat into 20–30 s rather than
a 3 km echeloned 23-minute advance, and (3) a zero-width 4-dimensional exact
integer+second point-mass gate across 20/20 independent seeds is structurally
unrepresentable for a genuine stochastic simulator. Rather than weakening the
frozen envelope, REM-047 should be split at coordinator landing into the closed
causal-fidelity repair (Phase 134 / `REM-047a`) and an explicit follow-up
deficit (`REM-047b`) owning any future owner-approved echeloned 73 Easting
scenario representation and independent interval-based validation study.

## Cross-catalog scenario evaluation (`$evaluate-scenarios`, `--seed 42 --no-details`)

Baseline captured on clean `19db311` (`/tmp/sw-phase134-baseline/*.json`) vs
post-repair (`/tmp/sw-phase134-postrepair/*.json`) across all shipped scenarios
using `m1a1` or `m3a2_bradley` (excluding `benchmark_battalion` and
`benchmark_brigade`, which `evaluate_scenarios.py` excludes by policy) plus
`taiwan_strait`, `bekaa_valley_1982`, and `debecka_pass`:

| Scenario | Clean `19db311` Baseline | Phase 134 Post-Repair | Classification & Causal Explanation |
|---|---|---|---|
| `73_easting` | `blue/time_expired`, `t=360`, `cas=1` (`B=1, R=0`), `0` issues | `blue/force_destroyed`, `t=184`, `cas=21` (`B=0, R=21`), `0` issues | **EXPECTED IMPROVEMENT**: M1A1 GPS/TIS + M3A2 ISU + tactical heading fix eliminate 0-engagement sandstorm blindness. |
| `suwalki_gap` | `red/force_destroyed`, `t=168`, `cas=23` (`B=16, R=7`), `0` issues | `blue/morale_collapsed`, `t=168`, `cas=17` (`B=4, R=13`), `0` issues | **EXPECTED IMPROVEMENT**: M3A2 Bradley ISU + moving armor heading east toward opposing forces instead of due north reverses NATO's artificial sensor blindness. |
| `bekaa_valley_1982` | `blue/force_destroyed`, `t=45`, `cas=7` (`B=1, R=6`), `0` issues | `blue/time_expired`, `t=1440`, `cas=19` (`B=0, R=19`), `0` issues | **EXPECTED CHANGE**: Advancing F-16C/MQ-9 sensors orient west toward Syrian SA-6 batteries instead of north, neutralizing all 19/19 SA-6 batteries with 0 Blue losses (`force_destroyed` does not fire because disabled batteries are not counted without `count_disabled`). |
| `calibration_air_ground` | `blue/force_destroyed`, `t=88`, `cas=4` (`B=0, R=4`), `0` issues | `blue/force_destroyed`, `t=40`, `cas=10` (`B=0, R=10`), `0` issues | **EXPECTED CHANGE**: M1A1 GPS/TIS + advancing aircraft heading accelerates target acquisition and decisive engagement. |
| `korean_peninsula` | `blue/force_destroyed`, `t=581`, `cas=20` (`B=5, R=15`), `0` issues | `blue/force_destroyed`, `t=206`, `cas=19` (`B=3, R=16`), `0` issues | **EXPECTED CHANGE**: M3A2 Bradley ISU + forward heading during movement reduces Blue losses (`5 -> 3`) and resolves combat faster. |
| `debecka_pass` | `blue/force_destroyed`, `t=695`, `cas=77` (`B=52, R=25`), `0` issues | `blue/force_destroyed`, `t=168`, `cas=45` (`B=22, R=23`), `0` issues | **EXPECTED CHANGE**: Maneuvering units maintain travel heading toward enemy armor, cutting Blue casualties (`52 -> 22`) and duration. |
| `taiwan_strait` | `blue/time_expired`, `t=623`, `cas=15` (`B=1, R=14`), `0` issues | `blue/time_expired`, `t=869`, `cas=17` (`B=3, R=14`), `0` issues | **EXPECTED CHANGE**: Advancing air/naval units orient directional sensors along travel heading; identical winner/condition (`blue/time_expired`). |
| `coin_campaign` | `draw/time_expired`, `t=752`, `cas=6` (`B=0, R=6`), `0` issues | `draw/time_expired`, `t=749`, `cas=6` (`B=0, R=6`), `0` issues | **EXPECTED CHANGE**: Minor 3-tick timing shift from M3A2 Bradley ISU + heading; identical outcome and casualties. |
| `test_scenario` | `blue/force_destroyed`, `t=27`, `cas=6` (`B=0, R=6`), `0` issues | `blue/force_destroyed`, `t=24`, `cas=5` (`B=0, R=5`), `0` issues | **EXPECTED CHANGE**: M3A2 Bradley ISU + heading resolves engagement 3 ticks earlier with identical Blue victory. |
| `golan_campaign` | `red/force_destroyed`, `t=184`, `cas=63` (`B=28, R=35`), `0` issues | `red/force_destroyed`, `t=184`, `cas=63` (`B=28, R=35`), `0` issues | **UNCHANGED**: Clear daylight visibility; identical outcome, ticks, and casualties. |

## Completion Evidence Matrix

| Stage | Status | Evidence & Locators |
|---|---|---|
| **D** (Declared) | **Yes** | Phase 129 `mount_id`/`director_id`/`directed_mount_ids` on `m1a1_abrams.yaml` & `m3a2_bradley.yaml`, Tier 1 mappings in `equipment_mappings.py`, typed `heading` overrides in `73_easting/scenario.yaml`; `scripts/validate_scenario_data.py` (`444/444` keys, `0` errors, `0` warnings, `0` claim deficits). |
| **L** (Loaded) | **Yes** | `RuntimeLoadoutBuilder` + `ScenarioLoader` + `SimulationRuntimeFactory` verified by `test_catalog_validator.py`, `test_bindings.py`, `test_equipment_source_integrity.py`, `test_catalog_contract.py`, and `TestScenarioFullLoad` (`52/52` scenarios, `8,390/8,390` initial units, `1,202/1,202` override fields). |
| **W** (Wired) | **Yes** | `BattleMovementExecutor.execute` updates `Unit.heading` on horizontal movement; `BattleManager._targeting_sensor_in_fov` and `_targeting_fire_control` consume live `heading` and thermal directors (`test_73_easting_engagement_fidelity.py`). |
| **E** (Enabled/Controls) | **Yes** | Offline thermal-sight negative controls revert M1A1, M3A2, and 73 Easting to optical/NVG visibility limits (`NO_CONTACT`, `0` engagements); stationary/holding negative control proves `unit.heading` is never mutated without horizontal motion (`test_73_easting_engagement_fidelity.py`). |
| **X** (Exercised) | **Yes** | Production `SimulationRuntimeFactory -> RuntimeSession` runs across 20 held-out 73 Easting seeds (`11700..11719`) and 10 seed-42 catalog scenarios. |
| **O** (Outcome-affecting) | **Yes** | 73 Easting transforms from `0/20` engagements / `20/20` right-censored timeouts to `20/20` natural Blue `force_destroyed` victories (`19.60` mean T-72M destroyed, `1.95` mean BMP destroyed, `0.00` U.S. losses); offline negative control reproduces `0` engagements. |
| **P** (Persisted/Exposed) | **Yes** | Exact same-seed replay and v119 (`_CHECKPOINT_VERSION == 119`) fresh-runtime and in-place checkpoint continuation mid-advance (tick 100) and mid-combat (tick 180) match uninterrupted control identically (`test_73_easting_engagement_fidelity.py`), with `Unit.heading` and `EquipmentResolution.topology()` persisted cleanly. |

## Verification gates & review summaries

- **`$validate-conventions`**: **CLEAN** — zero Python `random`, zero
  module-level `np.random`, zero wall-clock reads, zero `print()`, ENU meter
  radians matching `CampaignManager`, strict Pydantic models preserved, `ruff
  check` exit 0 across all touched Python files.
- **`$audit-determinism`**: **DETERMINISTIC** — zero RNG draws added,
  deterministic ENU `atan2(dx, dy) % (2*pi)` heading update, exact same-seed
  replay and v119 fresh/in-place checkpoint continuation proven in
  `test_73_easting_engagement_fidelity.py` and
  `test_battle_topology_continuation.py`.
- **`$simplify`**: **CLEAN** — 51 lines across 5 production/data files; zero
  new abstractions or unrelated churn; `_CHECKPOINT_VERSION == 119` unchanged.
- **`$validate-data`**: `uv run --no-sync python scripts/validate_scenario_data.py`
  -> `PASSED` (`51` sensors, `184` units, `444/444` registry keys, `52`
  scenarios, `8,390/8,390` initial units, `1,202/1,202` override fields, `0`
  errors, `0` warnings, `0` historical-claim deficits).
- **Focused & boundary pytest suites**:
  - `tests/integration/targeting/test_73_easting_engagement_fidelity.py`: **5 passed** (`92.17s`)
  - `tests/unit/data/test_catalog_validator.py`, `tests/unit/loadout/test_bindings.py`, `tests/unit/loadout/test_equipment_source_integrity.py`, `tests/unit/loadout/test_equipment_mapping.py`: **80 passed** (`8.65s`)
  - `tests/unit/validation/` + `tests/unit/data/`: **1,054 passed** (`71.30s`)
  - `tests/integration/loadout/` + `tests/integration/movement/`: **78 passed** (after updating `test_runtime_diagnostics.py` for Phase 134 heading delta; re-verified below)
  - `tests/integration/targeting/` + `tests/integration/checkpoint/test_targeting_continuation.py` + `test_mount_director_continuation.py` + `test_battle_topology_continuation.py`: **all passed** (note: in `test_fog_of_war_contacts.py`, `test_contacts_continue_through_coast_loss_redetection_and_events` had a pre-existing failure on base `19db311` where static WW1 `iron_duke_bb` ships route/surrender at tick 98 under Phase 120 / REM-033; untouched by Phase 134)
  - `tests/integration/runtime/test_multi_battle_topology.py`: **7 passed** (`15.51s`)
  - `tests/validation/scenarios/test_catalog_contract.py` + `test_campaign_library.py::TestScenarioFullLoad`: **55 passed**
  - `tests/validation/historical/test_accuracy.py::TestScenarioEvaluatorCatalogContract`: **2 passed** (`0.20s`)
- **Static, docs, & evidence gates**:
  - `uv run --no-sync ruff check ...`: **All checks passed!**
  - `uv run --no-sync python scripts/validate_test_evidence.py`: exit `0` (`590` annotated definitions, `514` scopes)
  - `uv run --no-sync python scripts/validate_docs_links.py`: exit `0`
  - `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase134-docs-site`: exit `0` (`3.75 s`)
  - `git diff --check`: exit `0`

## Exclusions and coordinator handoff items

- **Suites not run in this worker slice**: full disjoint partitions
  (`standard`, `slow-only`, `benchmark-only`, `slow-benchmark`, `api`, `e2e`),
  `terrain` profile, full 46-scenario `TestCurrentEngineTerminalSnapshot` slow
  run, and `frontend/` checks (no `api/` or `frontend/` files modified).
- **Pre-existing `19db311` failure observed (untouched)**:
  `tests/integration/checkpoint/test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events`
  terminates at tick 98 via `time_expired` because WW1 `iron_duke_bb` units
  enter `ROUTING`/surrender under Phase 120 (`19db311`), independent of Phase
  134 edits.
- **Shared registries left untouched for coordinator landing**:
  1. `docs/remediation-backlog.md`: update `REM-047` with Phase 134 causal
     engagement-fidelity closure (`REM-047a`) and open/split explicit follow-up
     deficit (`REM-047b`) for the immutable frozen point-mass study-scope
     mismatch (`force_destroyed threshold: 0.4` + single-line deployment + 4D
     exact 20/20 point-mass gate), retaining `scenario.73_easting.documented_outcomes`
     as `unsupported`.
  2. `docs/development-phases-block18.md`: update Phase 134 status to reflect
     landed causal engagement-fidelity repairs and split follow-up disposition.
  3. `docs/devlog/index.md` & `mkdocs.yml`: add `docs/devlog/phase-134.md` and
     `docs/specs/73-easting-engagement-fidelity.md` navigation entries.
  4. `tests/validation/historical/test_accuracy.py` &
     `data/validation/historical_claims.yaml`: when refreshing the 46-scenario
     seed-42 `CURRENT_ENGINE_TERMINAL_SNAPSHOT` and its paired
     `regression.current-engine-terminal-snapshot` SHA-256 digest in
     `historical_claims.yaml`, reflect the verified post-Phase-134 rows
     (`73_easting: ("blue", "force_destroyed")`,
     `suwalki_gap: ("blue", "morale_collapsed")`,
     `bekaa_valley_1982: ("blue", "time_expired")`, alongside any prior-phase
     shifts already present on `19db311`).

## Postmortem

### What worked well

- Running a full tick-by-tick deterministic causal trace on seed `11700` *before*
  editing any file caught **Defect 2** (`battle_movement_executor.py` never
  updating `unit.heading`), which an ablation immediately proved would have kept
  73 Easting at `0` engagements and `0` kills even after adding M1A1 and M3A2
  thermal sights.
- Empirical inspection of `battle.py`, `battle_engagement_executor.py`, and
  `detection.py` confirmed that `SensorType.THERMAL` already bypasses optical
  `visibility_m`, preventing an unnecessary and risky rewrite of working thermal
  visibility code.
- Tier 1 military research corrected the M1A1 sight nomenclature (`GPS Thermal
  Imaging System (TIS)` per TM 9-2350-264-10 / ATP 3-20.15 rather than the
  M60A3's `AN/VSG-2`) and M3A2 `ISU Thermal Sight` mount bindings (directing
  both `main_autocannon_25mm` and `atgm_tow2_launcher` while preserving
  `"TOW-2 ATGM"` as a mountless carried `STORE`).
- Running the 10-scenario seed-42 comparison exposed and explained genuine
  cross-catalog improvements from the tactical heading repair (notably
  `suwalki_gap` reversing NATO blindness and `bekaa_valley_1982` achieving 0
  Blue air losses and 19/19 SA-6 neutralization).

### What to watch in future phases

- Any future work seeking a passing historical backtest of 73 Easting must
  remain cleanly separated from Phase 117's frozen study: it would require an
  owner-approved echeloned 70–73 Easting scenario representation (not a
  single-line `x = 5900 m` deployment terminated at 40% losses) paired with a
  newly predeclared, independent, interval-valued stochastic study plan rather
  than weakening `73_easting_phase117.yaml`.
- Because tactical movement now updates `unit.heading` on every horizontal move,
  future scenario authoring for static/defending formations with narrow-FOV
  sights (`fov_deg < 360`) should explicitly declare `overrides.heading` facing
  the expected threat axis (following `ins_hanit_2006` and `73_easting`).
- **Postmortem Verdict**:
  - **Scope**: on target (minimal source-backed causal repairs; zero envelope
    weakening or parameter tuning).
  - **Quality**: high (`51` production/data lines across 5 files; zero lint or
    convention findings; full replay & v119 continuation proof).
  - **Integration**: fully proven across D/L/W/E/X/O/P.
  - **New deficits**: tracked split follow-up (`REM-047b`) for the structurally
    non-equivalent frozen 4D point-mass study vs single-line `threshold: 0.4`
    scenario scope; pre-existing `19db311` failure noted on
    `test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events`.
  - **Action items**: coordinator shared-registry landing updates listed above.
