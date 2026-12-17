# Scenario Library

This page catalogs all available scenarios and documents the YAML format for creating or modifying them.

---

## How Scenarios Work

The simulation pipeline:

```
YAML or typed config -> SimulationRuntimeFactory -> PreparedScenario
                     -> ScenarioLoader -> SimulationEngine -> RuntimeSession
```

1. A scenario YAML defines terrain, forces, objectives, victory conditions, and optional subsystems
2. `SimulationRuntimeFactory` validates and freezes source/config/data/era identity
3. `PreparedScenario.build()` uses `ScenarioLoader` to load definitions and wire engines
4. `RuntimeSession` advances the resulting `SimulationEngine`

`stochastic_warfare.simulation.scenario` remains the compatibility import
surface. Configuration, live context, checkpoint orchestration, and loading
are owned by `scenario_config.py`, `runtime_context.py`,
`context_checkpoint.py`, and `scenario_loader.py`. Existing facade imports
remain supported while new implementation code uses the narrower owners.

## Scenario YAML Format

### Identity Fields

```yaml
name: "73 Easting - Eagle Troop Engagement"
date: "1991-02-26T16:18:00Z"       # ISO 8601 date (historical scenarios)
duration_hours: 0.5                  # max scenario duration
era: modern                          # modern | ww2 | ww1 | napoleonic | ancient_medieval
```

The production factory resolves the named registered era before constructing
any RNG, clock, terrain, force, or engine. It freezes the selected `EraConfig`
and one effective runtime contract into the prepared scenario, so later
registry replacement cannot alter an already prepared run. A new preparation
resolves and captures the replacement.

### Which production fields can the campaign importer project?

`CampaignDataLoader` (`HistoricalCampaign`) projects a strict, reviewed subset
of `CampaignScenarioConfig` roots: `name`, `date` (or input alias `start_time`),
`master_seed`, `duration_hours`, `latitude`, `longitude`, `era`,
`tick_duration_seconds`, `tick_resolution`, `weather_conditions`, `terrain`,
`sides` (excluding input-only `roe_level`), `objectives`, `victory_conditions`,
`reinforcements`, and `calibration_overrides`, alongside validation-only
`documented_outcomes`, `sources`, and `ai_expectations`. All other production
roots (`behavior_rules`, `cbrn_config`, `commander_config`, `deployment`,
`dew_config`, `escalation_config`, `ew_config`, `indirect_fire`,
`initial_ieds`, `logistics`, `school_config`, `scripted_events`,
`space_config`) are rejected explicitly rather than silently dropped.

`CampaignRunner` requires an explicit source `era` under `purpose="validation"`
(its default) and records `CampaignProjectionProvenance` (`authored_registry_id`,
`selected_registry_id`, `resolved_era`, and source/config fingerprints).

### Saving a campaign result summary

Completed `CampaignRunResult` objects expose `save_summary(path)` to persist a
versioned `campaign-run-summary-v2` JSON record containing `catalog_revision`,
`seed`, `ticks_executed`, `duration_simulated_s`, `terminated_by`,
`winning_side`, and `projection_provenance`. `CampaignResultSummary.load(path)`
reloads it independently without consulting the live era registry or source YAML.

### Tick Cadence and Era Contracts

```yaml
tick_resolution:
  strategic_s: 3600.0
  operational_s: 300.0
  tactical_s: 5.0
```

Scenario-authored `tick_resolution` values and the alternative uniform
`tick_duration_seconds` shorthand accept non-boolean integers or floats,
normalize them to floats, and require a finite positive value exactly
representable at microsecond precision. The resulting cadence must be
executable through the scenario's declared calendar horizon. The uniform
shorthand sets all three resolutions and cannot be combined with a selected
era that declares a sparse tick override.

Custom registered eras may sparsely override the three cadence values and the
medical minor/serious/critical treatment or maintenance repair duration. Those
are typed registry declarations, not arbitrary scenario YAML dictionaries.
Unlike scenario cadence inputs, every authored era-override value must be an
actual strict float (`5.0`, not integer `5`). Unknown keys and the former
unsupported C2/nuclear fields reject. Built-in era presets currently declare
no cadence or physics numbers because the historical values previously stored
there were unsourced.

One resolved contract constructs the clock, engine interval cadence, medical
and maintenance configs; participates in runtime/API fingerprints; and
persists unchanged inside current checkpoint format 119. It does not automatically admit battle
casualties, create facilities, register equipment for maintenance, initiate
repairs/spares, construct communications equipment topology, or schedule a
nuclear action. See the [era reference](../reference/eras.md) and
[Phase 114 contract](../specs/era-override-execution.md).

### Terrain

```yaml
terrain:
  width_m: 6000                     # east-west extent in meters
  height_m: 4000                    # north-south extent in meters
  cell_size_m: 50.0                 # raster cell resolution
  base_elevation_m: 200.0           # base ground elevation
  terrain_type: flat_desert          # terrain preset
```

### Weather

```yaml
weather_conditions:
  visibility_m: 800
  wind_speed_mps: 8.0
  wind_direction_deg: 270
  temperature_c: 18.0
  precipitation: none                # none | light_rain | heavy_rain | snow | fog
  cloud_cover: 0.3                   # 0.0 to 1.0
  humidity: 0.25
  sea_state: 3                       # 0-9 (naval scenarios)
```

### Forces (Campaign Format)

Modern scenarios use the campaign `sides` format:

```yaml
sides:
  - side: blue
    units:
      - unit_type: m1a2              # references data/units/armor/m1a2_abrams.yaml
        count: 9
      - unit_type: m3a2_bradley
        count: 12
    experience_level: 0.8            # 0.0 to 1.0
    morale_initial: STEADY           # STEADY | SHAKEN | BROKEN | ROUTED | SURRENDERED
    commander_profile: aggressive    # references data/commander_profiles/
    doctrine_template: us_fm3_0      # references data/doctrine/
    depots:
      - depot_id: fob_alpha
        position: [500, 2000]
        capacity_tons: 2000
        throughput_tons_per_hour: 50.0
```

### Objectives and Victory Conditions

```yaml
objectives:
  - objective_id: obj_alpha
    position: [3000, 2000]
    radius_m: 500
    type: territory

victory_conditions:
  - type: territory_control
    side: blue
    params:
      required_fraction: 1.0
  - type: force_destroyed
    side: blue
    params:
      threshold: 0.7
  - type: time_expired
    side: red
    params:
      max_duration_s: 1800
```

**Victory condition types**: `territory_control`, `force_destroyed`,
`time_expired`, `morale_collapsed`, `supply_exhausted`, and
`attrition_ratio`. Legacy `ceasefire` and `armistice` entries are non-executable
markers and are rejected at scenario parse time.

### Reinforcements

```yaml
reinforcements:
  - side: blue
    arrival_time_s: 3600             # arrive at 1 hour
    arrival_sigma: 0.15              # optional log-normal timing uncertainty
    position: [500, 2000, 0]         # ENU metres; altitude is optional
    units:
      - unit_type: rifle_squad
        count: 4
```

The production engine installs this schedule automatically. Due waves are
checked at every simulation resolution, and each arriving unit receives the
same declared weapon and sensor loadout as an initial unit. A wave is atomic:
an invalid or failed unit leaves the whole wave pending for retry.

Per-unit reinforcement `overrides` are not currently a typed runtime contract
and are rejected. Define a distinct unit-catalog entry when a wave needs a
different loadout or entity configuration.

### Logistics

Production logistics is opt-in. Omission and `enabled: false` are equivalent;
legacy `sides[].depots` metadata remains valid but does not create stock,
invent unit capacity, or connect a supply network.

An enabled excerpt declares the depot state on its owning side and the runtime
profiles/routes at the scenario root:

```yaml
sides:
  - side: blue
    units:
      - unit_type: m1a2
        count: 4
    depots:
      - depot_id: blue_main
        position: [500, 2000, 0]       # finite ENU metres
        depot_type: DEPOT              # exact DepotType name
        condition: 1.0
        capacity_tons: 1000
        throughput_tons_per_hour: 100
        initial_inventory:
          - supply_class: CLASS_I      # exact SupplyClass name
            item_id: water_potable     # data/logistics/supply_items catalog ID
            quantity: 20000            # item-native quantity

logistics:
  enabled: true
  update_interval_seconds: 3600
  unit_profiles:
    - side: blue
      unit_type: m1a2
      initial_inventory:
        - {supply_class: CLASS_I, item_id: water_potable, quantity: 20}
      maximum_inventory:
        - {supply_class: CLASS_I, item_id: water_potable, quantity: 100}
      idle_consumption_per_hour:
        - {supply_class: CLASS_I, item_id: water_potable, quantity: 5}
  route_templates:
    - route_id: blue_main_armor
      side: blue
      depot_id: blue_main
      unit_types: [m1a2]
      transport_mode: ROAD             # exact TransportMode name
      transport_speed_kph: 40
      capacity_tons_per_hour: 100
      condition: 1.0
```

The enabled schema forbids unknown fields. Every initial and reinforcement unit
type needs exactly one same-side profile. Items must exist in the effective
supply catalog and match their declared class; maxima must cover initial and
idle entries. Depot IDs are globally unique, explicit inventory may be empty,
and declared inventory mass cannot exceed capacity. Route templates expand to
same-side direct depot-to-unit routes only.

At every crossed fixed-time boundary, the engine updates route state, performs
deterministic mass/throughput/condition-bounded resupply, then debits the exact
eligible idle rate. Only active units that stayed stationary and out of battle
for the interval receive that rate. March/combat demand and synchronization
with live fuel tanks or weapon magazines are not yet part of this contract.
Delivery events and full topology/cadence state are exposed through the normal
event and checkpoint boundaries.

### Scheduled Time-on-Target Fire

Preplanned time-on-target missions are opt-in under the strict
`indirect_fire` block. A populated mission also requires one positive
whole-second `tick_duration_seconds`; every derived fire time and common impact
must align exactly to that cadence.

Plausible misspellings or misplaced feature keys fail validation instead of
silently selecting the disabled default. This includes snake/camel/compact
forms such as `indrect_fire`, `timeOnTargetMissions`, `totPlan`,
`enableTimeOnTarget`, and `enable_tot`; unrelated historical root metadata
remains compatible.

```yaml
tick_duration_seconds: 5

indirect_fire:
  enable_time_on_target: true
  time_on_target_missions:
    - mission_id: blue_validation_tot
      target_unit_id: red_hemtt_0000
      target_position:                 # internal ENU metres
        easting: 22000
        northing: 10000
        altitude: 0
      impact_time_s: 120               # seconds from scenario start
      rounds_per_battery: 1
      batteries:
        - unit_id: blue_m109a6_0000
          source_equipment_index: 0    # exact Phase 109 attachment
          weapon_id: m284_155mm
          ammo_id: m982_excalibur
          time_of_flight_s: 60         # authored fire-control hang time
        - unit_id: blue_m109a6_0001
          source_equipment_index: 0
          weapon_id: m284_155mm
          ammo_id: m982_excalibur
          time_of_flight_s: 55
```

Mission IDs are unique, and battery unit IDs are unique within each mission;
each mission has one to six batteries. Battery and target IDs name exact
initial-roster units, and the source index must identify the declared weapon
attachment on that unit. The round count cannot exceed the attachment's
represented-system multiplier. The loader rejects friendly targets,
unsupported categories or target domains, incompatible or nonlethal
ammunition, impossible range/time data, aggregate magazine overbooking, and
schedules that violate the attachment's quantity-aware firing rate.

At runtime, each battery gets one scheduled fire attempt. A successful fire
consumes its exact live magazine, advances cooldown and maintenance state, and
stores its generated impacts. Inactive, moving, displaced, inoperable,
depleted, or cooling-down batteries produce explicit terminal rejection
reasons instead of retries. All fired batteries resolve against the target's
then-current position at the common impact time. The recorder and
`GET /api/runs/{run_id}/events` expose one `TimeOnTargetMissionEvent` with the
ordered battery results, mission outcome, impact counts, target effect, and
before/after status.

The authored `time_of_flight_s` is a whole-second fire-direction input, not a
simulated firing-table solution. The production path currently supports tube
artillery/mortars with positive-radius lethal rounds, not rocket artillery,
smoke, or illumination. It also cannot authenticate a later live-magazine
increase as a reload because live Class V replenishment has no persisted
production provenance; such checkpoint state rejects rather than being
guessed valid.

### Calibration Overrides

Calibration overrides change the current model configuration. They can support
a predeclared, source-backed fitting study, but a fitted value or a passing
regression seed does not by itself establish historical accuracy. Phase 117's
typed historical-study boundary separates calibration/training lineage from
held-out evidence, runs exact declared seeds through the production runtime,
and refuses promotion unless all source, plan, artifact, ledger, and Git
bindings satisfy the accepted-evidence contract. The current catalog has zero
production-validated scenarios.

```yaml
calibration_overrides:
  hit_probability_modifier: 1.0
  target_size_modifier: 1.0
  thermal_contrast: 1.5
  morale_degrade_rate_modifier: 0.3
  blue_cohesion: 0.9
  red_cohesion: 0.5
```

The loader resolves this schema once into an immutable,
recursively frozen `ResolvedCalibration`. `SimulationContext.cal_flat` is its
stable read-only hot-path view; `CalibrationSchema.to_flat_dict()` returns a
detached mutable compatibility copy rather than another runtime owner.

Two environment gates have exact range semantics:

- With `enable_air_combat_environment: true`, the production air-to-air route
  derives a finite positive headwind/tailwind modifier and passes it to
  `AirCombatEngine`. The modifier changes only BVR range eligibility and
  BVR range-dependent resolution; WVR/guns selection and the reported
  geometric range are unchanged. Disabled/default behavior is exactly `1.0`.
- With `enable_acoustic_layers: true`, sonar candidate discovery uses a
  conservative 6x ceiling covering the supported 3x surface-duct and 2x
  convergence-zone benefits. The exact acoustic resolver still decides final
  eligibility and applies thermocline, shadow-zone, and disabled controls.
  The wider prefilter may admit extra candidates but may not cull a candidate
  that the exact positive-layer path can acquire.

`enable_sensing_aware_standoff` is a strict boolean calibration field and
defaults to `true`. In the default mode, automatic tactical movement holds only
when the runtime has a current owner-side contact plus an exact live
weapon/sensing/fire-control solution within its authorized range. Movement and
ordinary direct engagement consume the same immutable tick/battle/shooter
decision. Setting the field to `false` makes automatic tactical standoff range
exactly `0.0`; it does not restore catalog-maximum holding or alter explicit
defensive, emplaced, wave-release, indirect-fire, bomb, torpedo, or ASW owners.

```yaml
calibration_overrides:
  enable_sensing_aware_standoff: true
  target_selection_mode: threat_scored  # closest, nearest, or threat_scored
```

The loader uses the unit's exact authored weapon and sensor mappings. It does
not invent a missing sensor, promote a search sensor to fire control, or extend
an attachment to scenario visibility. `closest` and its accepted `nearest`
alias choose by distance; `threat_scored` is deterministic but is not yet a
claim of a complete availability-aware threat optimizer (REM-043 / Phase 130).
The Salamis regression demonstrates the existing authored naval target domain
for ancient projectile/melee attachments; it does not widen those weapons to
other domains.

The five governed performance controls are also strict boolean calibration
fields. They are behavior-bearing model controls, not interchangeable speed
switches:

```yaml
calibration_overrides:
  enable_detection_culling: true
  enable_scan_scheduling: false
  enable_lod: false
  enable_soa: false
  enable_parallel_detection: false
  lod_nearby_interval: 5
  lod_distant_interval: 20
  lod_hysteresis_ticks: 3
```

Detection culling, SoA selection, and parallel detection are classified as
semantics-preserving execution optimizations and are the three currently
supported governed flags. Scan scheduling intentionally uses each sensor's
authored scan interval, and LOD intentionally reduces only sensing cadence by
ACTIVE/NEARBY/DISTANT tier; those two remain model-fidelity approximations, but
their support disposition is now
`unsupported_failed_semantic_validation`. LOD never reduces movement,
engagement, morale, damage, or any other non-sensing integration rate.

The immutable schema-2 `phase118-performance-semantics-v7` study completed all
96 pairs / 396 attempts and independently reloaded as an eligible terminal
`FAIL` under `EXTERNALLY_CONTENDED`; its manifest artifact SHA-256 is
`bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`.
Current scenario YAML, REST requests, comparisons/sweeps, live runtime drift,
and current checkpoints reject `enable_scan_scheduling: true`,
`enable_lod: true`, or a nondefault value for any of the three `lod_*` fields.
The listed LOD values are compatibility defaults, not tunable supported
settings. Authored configuration, typed calibration, flattened hot-path
calibration, and the committed execution receipt must agree before work or
receipt exposure. The canonical support table and retained evidence identity
are available from `GET /api/meta/performance-flags`.

The dormant scan-deferral algorithm, observer-support codecs, and archived
format-118 state remain documented, but current supported production cannot
emit a non-null observer-track support. REM-054 / Phase 141 owns restoring a
supported production-reachable path. The
terminal v6 `ERROR` is retained at
`branch=evidence/full; path=docs/evidence/phase-118/v6-terminal/` (manifest
artifact SHA-256
`eb8e12f147c14ee4e83e7f5e80e4b1e50aa2bfe847d5e5e681b2462f7850051a`), and
the terminal v7 `FAIL` is retained at
`branch=evidence/full; path=docs/evidence/phase-118/v7-terminal/` (manifest
artifact SHA-256
`bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`).
Those locators currently name a local, unpublished branch pending a separate
evidence-remote or Git LFS decision. Ordinary `main` validation does not fetch
or reinterpret either archive. Neither archive nor externally contended
execution establishes a speedup or historical-calibration claim. The accepted
qualified-negative postmortem closed Phase 118 / REM-031; REM-055 / Phase 142
tracks the separately measured runtime regression.

### Optional Subsystems

Optional EW, space, and CBRN suites require an explicit true enable flag:

```yaml
ew_config:                           # Electronic Warfare
  enable_ew: true
  enable_jamming: true
  enable_spoofing: true

space_config:                        # Space & Satellite
  enable_space: true
  constellation_ids:
    - gps_navstar
  enable_asat: false

cbrn_config:                         # CBRN Effects
  enable_cbrn: true
  update_interval_s: 10.0
  auto_mopp_response: true

escalation_config:                   # Escalation Ladder (strict EscalationLadderConfig)
  entry_thresholds: [0.0, 0.15, 0.25, 0.35, 0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95]
  hysteresis_factor: 0.7
  cooldown_s: 3600.0

school_config:                       # Doctrinal AI Schools
  unit_assignments:
    blue_m1a2_0000: maneuverist
    red_t72m_0000: attrition

dew_config:                          # Directed Energy Weapons (strict DEWConfig)
  base_extinction_per_km: 0.2        # Beer-Lambert atmospheric extinction
  min_transmittance: 0.01            # Minimum transmittance threshold
  default_target_thermal_mass_kj: 50.0
  cooldown_multiplier: 1.5           # Scales weapon ROF cooldown
```

EW, Space, and CBRN require their explicit true enable flags; omitting their
block/flag or setting the flag false leaves that suite absent. Escalation and
DEW use one unambiguous absent-vs-present contract: omitting the block or
setting it to `null` disables the suite (no engines constructed, no events or
resource mutations); any non-null mapping (`{}` for strict typed defaults or a
subset of supported fields) enables the suite and constructs its engines from
the validated typed model. Retired switch keys
(`escalation_config.enable_escalation`, `dew_config.enable_dew`, and
`dew_config.enable_laser`), removed dead fields (`dew_fire_probability`,
`armored_target_thermal_mass_kj`), and any unknown or enable-like proxy keys
are rejected at parse time, API validation, and data validation.
`escalation_config` validates strictly against `EscalationLadderConfig` and
drives live stalemate, political-pressure, desperation, hysteresis, and
cooldown-gated `EscalationLevelChangeEvent` evaluation in `SimulationEngine`.
`dew_config` validates strictly against `DEWConfig` and drives live
atmospheric transmittance, thermal-mass Pk, HPM falloff, and
`cooldown_multiplier`-gated `DEWEngagementEvent` resolution on catalog
DEW-capable loadouts (such as `de_shorad` and `iron_beam`). See
[Phase 137](../devlog/phase-137.md) for the behavioral contract and evidence.
The registered `era` can forbid EW, Space, or CBRN; explicitly enabling a
forbidden suite is a load error. Era gates also
reject forbidden GPS/PGM guidance, thermal sensors, finite data links, and
sensor types outside the era allowlist.

`school_config` is different from the flag-enabled suites: its strict source
schema accepts only exact `unit_assignments`. Unit IDs are the deterministic
runtime IDs derived from the authored side, unit type, and ordinal; unknown
units or schools fail before construction. Per-side doctrine experiments use
the typed Doctrine Compare boundary rather than `blue`, `red`,
`blue_school`, `red_school`, or `enable_schools` proxy keys, all of which are
rejected.

Constructing an enabled CBRN suite does not schedule a chemical, biological,
radiological, or nuclear action. Typed production action/owner/delivery/target
topology remains
[REM-037](../remediation-backlog.md#rem-037-cbrn-has-no-typed-scheduled-action-boundary).

### Documented Outcomes

Legacy documented outcome metadata is catalog history and is not production
historical-validation evidence. `HistoricalClaimLedgerLoader` inventories and
source-audits repository claims separately. Scenario list and detail APIs
publish only that ledger's typed `historical_validation` summary; detail
responses remove `documented_outcomes` and `sources` from the returned config.
See the [historical outcome-envelope contract](../specs/historical-outcome-envelope-integrity.md).

```yaml
documented_outcomes:
  - name: exchange_ratio
    value: 28.0
    tolerance_factor: 2.0
    unit: "red:blue destroyed"
    source: "McMaster, Eagles in the Desert"
    source_quality: 1
    notes: "Eagle Troop only"
```

The retained Phase 117 73 Easting artifact completed as `FAIL`: 0/20 runs met
the full joint envelope, the one-sided lower confidence bound was 0.0, and the
study was not promotion-eligible. It therefore leaves 73 Easting unsupported.
The retained artifact SHA-256 is
`57bfe7d89575e721d9cee30c213505c760da3cede642624c7ed7532051e524f4`;
its local, unpublished locator is
`branch=evidence/full; path=docs/evidence/phase-117/73-easting-phase117.json`,
pending a separate evidence-remote or Git LFS decision.

---

## Modern Scenarios

### Engagement Scenarios

| Scenario | Description | Duration | Key Features |
|----------|-------------|----------|--------------|
| **73 Easting** | Eagle Troop vs Iraqi armor, 1991 | 30 min | Desert, thermal advantage, aggregate historical status unsupported; current-engine regression evidence; Phase 117 study `FAIL` |
| **Debecka Pass** | US SF + Peshmerga vs Iraqi 1st Mech, 2003 | 4 hr | Javelin ATGM, CAS, ridgeline defense, Block 11 current-engine regression reference |
| **Khafji** | Iraqi III Corps vs Saudi/Qatari/USMC/coalition air + USS Missouri, 1991 | 72 hr | Full-OOB 233 units, hybrid tick resolution, naval gunfire, AC-130, multi-domain, Block 11 current-engine regression reference |
| **Fallujah Phase Line Fran** | USMC RCT-1/RCT-7 + Army TF 2-7 CAV vs insurgent defenders, 2004 | 120 hr | Urban combat, HBIED pre-emplacement, AC-130U, and legacy scripted-action declarations; typed effect/continuation integrity is queued under REM-045, Block 11 current-engine regression reference |
| **Bint Jbeil 2006** | IDF Golani/Paratrooper/Armor + Egoz SOF vs Hezbollah tank hunters, 2006 | 240 hr | ATGM-vs-MBT (Kornet + RPG-29 vs Merkava Mk III/IV), urban hills, reserve-mobilization morale gap, contested outcome (DRAW_SCENARIO), Block 11 current-engine regression reference |
| **INS Hanit 2006** | Sa'ar 5 corvette vs Hezbollah coastal C-802 Noor ASCM strike, 2006 | 2 hr | Naval ASCM engagement, degraded-ECM posture, sea-skimming cruise missile, Barak-1 PD SAM, Block 11 current-engine regression reference |
| **Falklands Naval** | Sheffield vs Exocet attack, 1982 | 1 hr | Naval, missile exchange |
| **Golan Heights** | Israeli defense vs Syrian armor, 1973 | 6 hr | Prepared defense, force ratio |
| **Bekaa Valley 1982** | Israeli SEAD vs Syrian IADS | 2 hr | EW, SEAD, air defense |
| **Gulf War EW 1991** | Coalition EW campaign | 4 hr | Full EW spectrum |

### Campaign Scenarios

| Scenario | Description | Duration | Key Features |
|----------|-------------|----------|--------------|
| **Falklands Campaign** | Full Falklands War campaign | Multi-day | Naval, amphibious, air |
| **Falklands San Carlos** | San Carlos air raids | 8 hr | Air defense, naval |
| **Falklands Goose Green** | 2 PARA assault | 12 hr | Infantry, combined arms |
| **Golan Campaign** | Full Yom Kippur War Golan sector | Multi-day | Defensive campaign |
| **Taiwan Strait** | Carrier strike vs amphibious assault | 24 hr | Air-naval, EW, escalation |
| **Korean Peninsula** | Combined arms defense | 96 hr | CBRN, combined arms |
| **Suwalki Gap** | NATO defense of Baltic corridor | 72 hr | EW, combined arms |
| **Hybrid Gray Zone** | SOF, insurgency, escalation | 168 hr | Unconventional, escalation |

### Special Scenarios

| Scenario | Description | Duration | Key Features |
|----------|-------------|----------|--------------|
| **Space GPS Denial** | GPS jamming/spoofing effects | 4 hr | Space, EW |
| **Space ISR Gap** | Satellite coverage gaps | 24 hr | Space ISR |
| **Space ASAT Escalation** | Hypothetical catalog-backed exact-target direct-ascent strike | 12 hr | Finite ASAT asset, debris, enabled/disabled control |
| **CBRN Chemical Defense** | Chemical attack and protection | 4 hr | CBRN, MOPP |
| **CBRN Nuclear Tactical** | Nuclear-action validation fixture | 2 hr | CBRN suite loads, but the authored scheduled detonation has no production consumer (REM-037) |
| **Halabja 1988** | Chemical attack on civilians | 4 hr | CBRN, civilian population |
| **Srebrenica 1995** | Escalation and war crimes | 72 hr | Escalation, consequences |
| **COIN Campaign** | Counterinsurgency operations | 720 hr | Insurgency, SOF, population |

### Calibration & Exercise Scenarios

| Scenario | Description | Duration | Key Features |
|----------|-------------|----------|--------------|
| **Calibration Arctic** | Cold weather engagement exercise | 4 hr | Ice crossing, environmental fatigue, cold weather |
| **Calibration Urban CBRN** | Urban CBRN defense exercise | 4 hr | CBRN, MOPP, urban terrain, environmental fatigue |
| **Calibration Air-Ground** | Combined air-ground exercise | 4 hr | Air routing, fuel consumption, ammo gate |

### Test Scenarios

| Scenario | Purpose |
|----------|---------|
| **test_scenario** | Minimal scenario for unit testing |
| **test_campaign** | Basic campaign loop testing |
| **test_campaign_multi** | Multi-battle campaign testing |
| **test_campaign_reinforce** | Reinforcement arrival testing |
| **test_campaign_logistics** | Phase 108 enabled logistics topology, cadence, resupply, and idle-demand fixture |
| **time_on_target_validation** | Phase 111 exact two-battery scheduled-fire, resource, target-effect, event/API, and checkpoint fixture |

### Internal Benchmark Fixtures

These catalog scenarios are large synthetic performance fixtures, not
historical-validation evidence.

| Scenario | Purpose |
|----------|---------|
| **Benchmark - Battalion Task Force (1,000 units)** | Six-hour battalion-scale runtime benchmark |
| **Benchmark - Brigade Combat Team (5,000 units)** | Six-hour brigade-scale runtime benchmark |

---

## Historical Era Scenarios

### WW2

| Scenario | Date | Description |
|----------|------|-------------|
| **Kursk** | 1943 | Largest tank battle in history |
| **Normandy Bocage** | 1944 | Hedgerow fighting |
| **Stalingrad** | 1942 | Urban combat |
| **Midway** | 1942 | Carrier battle |
| **Eastern Front 1943** | 1943 | Large-scale German-Soviet combined arms |

### WW1

| Scenario | Date | Description |
|----------|------|-------------|
| **Somme July 1** | 1916 | First day of the Somme |
| **Cambrai** | 1917 | First mass tank assault |
| **Jutland** | 1916 | Dreadnought fleet action |

### Napoleonic

| Scenario | Date | Description |
|----------|------|-------------|
| **Austerlitz** | 1805 | Napoleon's masterpiece |
| **Waterloo** | 1815 | Coalition defeat of Napoleon |
| **Trafalgar** | 1805 | Nelson vs Franco-Spanish fleet |

### Ancient & Medieval

| Scenario | Date | Description |
|----------|------|-------------|
| **Cannae** | 216 BC | Hannibal's double envelopment |
| **Salamis** | 480 BC | Greek trireme victory |
| **Hastings** | 1066 | Norman conquest of England |
| **Agincourt** | 1415 | English longbow vs French knights |

---

## Creating Custom Scenarios

### Using the Web UI (Clone & Tweak)

The easiest way to create a custom scenario is through the web UI's scenario editor:

1. Browse to any scenario's detail page
2. Click **Clone & Tweak** to open the editor with a copy of that scenario
3. Modify forces (add/remove units, adjust counts), terrain, weather, duration, and calibration
4. Toggle supported optional subsystems (EW, CBRN, Escalation, DEW); exact
   School and Space configurations can be removed but not created in this
   editor
5. Use the live YAML preview to verify your changes
6. Click **Validate** to check for errors, then **Run This Config** to execute

The editor validates your configuration against the engine's pydantic schema and shows inline errors. You can also click **Download YAML** to save your custom scenario to disk.

See the [Web UI Guide](web-ui.md#scenario-editor-clone-tweak) for a detailed walkthrough.

### Repository Scenario Skill

The repository-agent `$scenario` route (or the generated Claude `/scenario`
projection) provides an interactive workflow for creating sourced scenario
YAML. It is distinct from the `stochastic-warfare run` product CLI.

### Manual YAML Editing

1. Copy an existing scenario as a template
2. Modify forces, terrain, objectives, and victory conditions
3. Validate the file through the repository data boundary:

```bash
uv run --no-sync python scripts/validate_scenario_data.py \
  --file path/to/scenario.yaml
uv run --no-sync stochastic-warfare run path/to/scenario.yaml \
  --seed 42 --max-ticks 10
```

The second command uses the production factory/session path. Direct
`ScenarioLoader` construction remains a supported lower-level subsystem
boundary, not the product runner. Catalog names resolve below the selected
catalog; relative explicit paths resolve from the invocation working
directory.

### Tips

- Unit types must match YAML filenames in `data/units/` (or `data/eras/{era}/units/`)
- Terrain dimensions should be appropriate for the engagement scale
- Victory conditions need at least one terminal condition to end the simulation
- Calibration overrides must remain source-backed and may not conceal a known
  engine or data-model gap
- Optional subsystem configs can be omitted entirely to disable them
