# Phase 137 — Escalation and DEW Configuration Integrity

**Status: Implementation and verification complete (`REM-050` ready to close at landing).**

## Contract & Scope

Phase 137 closes
[REM-050](../remediation-backlog.md#rem-050-escalation-and-dew-scenario-configuration-is-not-behaviorally-authoritative)
from [Block 19](../development-phases-block19.md#phase-137-escalation-and-dew-configuration-integrity)
starting from clean HEAD `4f47565`.

### Unambiguous Absent / Disabled / Enabled Contract

Both `escalation_config` and `dew_config` follow one strict, unambiguous contract
across scenario parsing (`CampaignScenarioConfig` / `parse_campaign_scenario_config`),
revalidation (`load_campaign_scenario_config`), `SimulationRuntimeFactory`,
`ScenarioLoader`, `POST /api/scenarios/validate`, `POST /api/runs/from-config`,
and `scripts/validate_scenario_data.py`:

- **Absent / disabled**: Omitting the field or setting it to `null` (`None`)
  disables the suite. Neither `escalation_engine` (nor its companion political,
  consequence, and war-termination engines) nor `dew_engine` is constructed, and
  zero escalation or DEW events, state transitions, or charge deductions occur.
- **Present / enabled**: Any non-null mapping (`{}` for strict typed defaults, or
  a sparse/complete mapping of supported typed fields) enables the suite and
  constructs its runtime engine from the validated Pydantic model:
  - `escalation_config` validates strictly against `EscalationLadderConfig`
    (`entry_thresholds`, `hysteresis_factor`, `desperation_weights` with
    `casualty`, `supply`, `morale`, `stalemate`, `political`,
    `stalemate_normalize_s`, and `cooldown_s`).
  - `dew_config` validates strictly against `DEWConfig`
    (`base_extinction_per_km`, `humidity_extinction_coeff`,
    `precipitation_extinction_coeff`, `fog_extinction_per_km`,
    `min_transmittance`, `default_target_thermal_mass_kj`,
    `hpm_reference_range_m`, `hpm_shielding_reduction`, `hpm_base_pk`,
    `cooldown_multiplier`).
- **Fail-closed rejections**:
  - Retired on/off marker keys (`escalation_config.enable_escalation`,
    `dew_config.enable_dew`, `dew_config.enable_laser`) reject with explicit
    declaration errors.
  - Previously dead `DEWConfig` fields (`dew_fire_probability`,
    `armored_target_thermal_mass_kj`), enable-like proxy keys (`enabled`,
    `active`, `enable_hpm`, etc.), unknown keys, wrong types (booleans as
    numbers, numeric strings), non-finite `NaN`/`Inf`, and out-of-range values
    reject via `ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, revalidate_instances="always")`.

### Wave 0 Baseline vs. Phase 137 Delivery

Wave 0 (`b921e04`, `4292b4c`) landed retired switch rejection for
`enable_escalation`/`enable_dew`/`enable_laser`, `EscalationLadderConfig`
strict validation, and `EscalationLadderConfig.model_validate(esc_cfg)` inside
`ScenarioLoader._create_escalation_engines`. Phase 137 closes every remaining
behavioral, data, and persistence gap:

1. **Escalation runtime wiring & state ownership**:
   - Hardened `EscalationLadder` (`stochastic_warfare/escalation/ladder.py`) with
     read-only `config` and `current_level` properties, deterministic per-side
     stalemate tracking (`advance_stalemate`, resetting on full objective control,
     objective capture, or fresh opposing casualties), `last_desperation` tracking,
     and strict config-bound atomic `get_state()` / `set_state()` with canonical
     sorted keys.
   - Hardened companion configs and engines (`PoliticalPressureConfig` /
     `PoliticalPressureEngine`, `ConsequenceConfig` / `ConsequenceEngine`,
     `WarTerminationConfig` / `WarTerminationEngine`) with strict `ConfigDict`,
     finite bounded fields, `config` properties, and atomic fail-closed
     `get_state()` / `set_state()`.
   - Wired deterministic, RNG-free `_update_escalation_state(dt)` in
     `stochastic_warfare/simulation/engine.py` across `STRATEGIC`, `OPERATIONAL`,
     and `TACTICAL` resolutions (while keeping strategic-only SOF/insurgency/
     incendiary/drone-provocation hooks on `STRATEGIC` ticks). Every tick now
     advances per-side stalemate, updates `PoliticalPressureEngine` with real
     casualties and `stalemate_indicator`, computes composite desperation from
     real casualties, `StockpileManager` supply state, `morale_states`,
     stalemate duration, and `domestic_pressure`, and evaluates
     `EscalationLadder.evaluate_transition(...)` using `CommanderEngine`
     personality traits (`doctrine_violation_tolerance`, `escalation_awareness`).
2. **DEW strict schema, consumed config fields, and live state**:
   - Hardened `DEWConfig` (`stochastic_warfare/combat/directed_energy.py`) with
     strict `ConfigDict`, bounded finite fields, and removed the two dead
     unconsumed fields (`dew_fire_probability` and `armored_target_thermal_mass_kj`).
   - Wired `DEWConfig.default_target_thermal_mass_kj` (consumed when callers omit
     explicit `target_thermal_mass_kj`, including `EngagementEngine.route_engagement`)
     and `DEWConfig.cooldown_multiplier` (enforced via
     `weapon.can_fire_timed(current_time_s, cooldown_multiplier=self._config.cooldown_multiplier)`
     for both laser and HPM engagements, returning `aborted_reason="cooldown"`
     without spending charges or drawing RNG).
   - Added live `DEWEngine` telemetry (`engagements_executed`, `hits`,
     `aborts_by_reason`) and strict config-bound atomic `get_state()` /
     `set_state()` with deep-copied RNG staging.
3. **Scenario config, loader, and checkpoint boundaries**:
   - Wired `DEWConfig.model_validate` into `CampaignScenarioConfig` validation
     alongside `EscalationLadderConfig.model_validate`, plus typed
     `resolved_escalation_config()` and `resolved_dew_config()` accessors
     consumed by `ScenarioLoader._create_optional_engines` (`scenario_config.py`,
     `scenario_loader.py`).
   - Extended legacy format-118 checkpoint rejection in `SimulationEngine.set_state`
     to reject restoring legacy captures when either `escalation_config` or
     `dew_config` is enabled (`engine.py`).
4. **Real catalog DEW production fixture & behavioral proofs**:
   - Added `tests/integration/runtime/fixtures/dew_air_defense_validation/scenario.yaml`
     pairing real catalog DEW platforms (`de_shorad` carrying `de_shorad_50kw` +
     `kurfs_fire_control_radar` and `iron_beam` carrying `iron_beam_100kw` +
     `ground_air_defense_fire_control_radar`; zero proxy units) against real
     catalog `mq9` UAV targets with a typed `dew_config`.
   - Added comprehensive production-path tests in
     `tests/integration/runtime/test_escalation_dew_authority.py` plus unit
     hardening tests in `tests/unit/escalation/test_ladder_and_consequences.py`
     and `tests/unit/combat/test_directed_energy_physics.py`.
   - Updated `docs/guide/scenarios.md` Optional Subsystems documentation to match
     verified Phase 137 behavior.

## Completion Evidence Matrix

| Capability | D | L | W | E | X | O | P | Primary Verification Locators |
|---|---|---|---|---|---|---|---|---|
| Escalation configuration & ladder suite | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/escalation/ladder.py`, `political.py`, `consequences.py`, `war_termination.py`, `simulation/scenario_config.py`, `simulation/scenario_loader.py`, `simulation/engine.py`; `tests/unit/escalation/test_ladder_and_consequences.py::TestPhase137EscalationHardening`; `tests/integration/runtime/test_research_config.py`; `tests/integration/runtime/test_escalation_dew_authority.py` (schema, distinct A/B + disabled control, weights/cooldown/hysteresis A/B, fresh checkpoint continuation + atomic negative controls, API/provenance, scenario evaluation) |
| DEW configuration & catalog loadout suite | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/combat/directed_energy.py`, `simulation/scenario_config.py`, `simulation/scenario_loader.py`, `simulation/engine.py`, `tests/integration/runtime/fixtures/dew_air_defense_validation/scenario.yaml`; `tests/unit/combat/test_directed_energy_physics.py::TestPhase137DEWConfigAndBehavioralHardening`; `tests/integration/runtime/test_escalation_dew_authority.py` (schema + `validate_scenario_data.py` dead-field rejection, real `de_shorad`/`iron_beam` vs `mq9` engagements/events/charges/cooldown, `min_transmittance`/`cooldown_multiplier`/`default_target_thermal_mass_kj` A/B + absent/disabled control, fresh mid-cooldown checkpoint continuation + atomic negative controls, API/provenance, scenario evaluation) |

## Verification Results

All commands run with `uv run --no-sync` on the final Phase 137 working tree
(anchored on `4f47565`):

| Check | Command | Result |
|---|---|---|
| Focused unit + integration + checkpoint + API + catalog suite (18 paths) | `uv run --no-sync python -m pytest tests/integration/runtime/test_escalation_dew_authority.py tests/integration/runtime/test_research_config.py tests/unit/escalation/ tests/unit/combat/test_directed_energy*.py tests/unit/combat/test_engagement.py tests/unit/combat/test_prohibited_weapons.py tests/unit/simulation/test_tick_loop.py tests/unit/simulation/test_scenario_wiring.py tests/unit/c2/test_ai_runtime.py tests/unit/data/test_directed_energy_catalog.py tests/unit/data/test_catalog_loading.py tests/unit/regression/test_deficit_fixes.py tests/integration/checkpoint/test_catalog_revision.py tests/validation/scenarios/test_catalog_contract.py tests/validation/scenarios/test_special_operations_scenarios.py tests/validation/scenarios/test_campaign_library.py tests/validation/campaign/test_projection_contract.py tests/api/test_ignored_enable_markers.py -q --tb=short -o addopts=` | **1057 passed** in 128.52s (0 failed, 0 skipped, 0 warnings) |
| Static lint (`ruff`) | `uv run --no-sync ruff check stochastic_warfare/escalation/ stochastic_warfare/combat/directed_energy.py stochastic_warfare/simulation/scenario_config.py stochastic_warfare/simulation/scenario_loader.py stochastic_warfare/simulation/engine.py tests/unit/escalation/ tests/unit/combat/test_directed_energy_physics.py tests/integration/runtime/test_escalation_dew_authority.py` | **All checks passed!** (exit 0) |
| Full catalog & historical-claim data validation | `uv run --no-sync python scripts/validate_scenario_data.py` | **PASSED** (0 errors, 0 warnings; 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 initial units, 0 historical-claim audit deficits) |
| Single-file DEW fixture validation | `uv run --no-sync python scripts/validate_scenario_data.py --file tests/integration/runtime/fixtures/dew_air_defense_validation/scenario.yaml` | **PASSED** (exit 0, 0 errors, 0 warnings) |
| Scenario evaluation regression (`scripts/evaluate_scenarios.py`, seed 42) | `run_scenario(...)` on all 6 shipped escalation scenarios + DEW fixture | All 7 succeeded with expected winners and real live events: `taiwan_strait` (`blue`/`force_destroyed`, 1 esc, 43 pol), `srebrenica_1995` (`red`/`territory_control`, 1 esc, 1 pol), `halabja_1988` (`red`/`territory_control`, 1 esc, 5 pol), `eastern_front_1943` (`red`/`force_destroyed`, 2 esc, 34 pol), `hybrid_gray_zone` (`draw`/`time_expired`, 6 esc, 199 pol), `coin_campaign` (`draw`/`time_expired`, 5 esc, 57 pol), `dew_air_defense_validation` (`blue`/`force_destroyed`, 8 DEW events) |
| Test evidence audit | `uv run --no-sync python scripts/validate_test_evidence.py` | **exit 0** (584 annotated definitions, 154 `behavioral_oracle`, 376 `structural_only`) |
| Docs link validation | `uv run --no-sync python scripts/validate_docs_links.py` | **exit 0** (`invalid_diagnostic: true`, `valid_exit_code: 0`) |
| Strict docs build | `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase137-docs-site` | **exit 0** (zero errors/warnings) |
| Whitespace / patch hygiene | `git diff --check` | **exit 0** |

### Exclusions & Residual Limitations

- **Unrun partitions**: Full repository disjoint partitions (`standard`, `api`,
  `e2e`, `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`,
  `benchmark-policy`, frontend `npm` checks, and Monte Carlo historical studies
  were not run in this worker slice.
- **Fixture location**: The real-catalog DEW validation scenario lives under
  `tests/integration/runtime/fixtures/dew_air_defense_validation/scenario.yaml`
  rather than `data/scenarios/` so the 52-scenario catalog count pinned by
  `tests/validation/scenarios/test_catalog_contract.py` and
  `tests/api/test_application_artifact.py` (outside this worker's file ownership)
  remains intact while still exercising the full production `data/` catalog,
  `ScenarioLoader`, `SimulationRuntimeFactory`, `validate_scenario_data.py`,
  `evaluate_scenarios.py`, and FastAPI `/api/runs/from-config`.
- **Companion escalation configs**: `PoliticalPressureConfig`,
  `ConsequenceConfig`, and `WarTerminationConfig` are hardened as strict typed
  engine configs constructed with defaults by `_create_escalation_engines`; they
  are intentionally not exposed as scenario YAML sub-blocks yet because war-crime
  and ceasefire triggers remain outside Phase 137 scope (`ceasefire`/`armistice`
  victory markers remain rejected).
- **DEW `visibility` forwarding**: `DEWConfig.fog_extinction_per_km` is consumed
  by `DEWEngine.compute_atmospheric_transmittance` and `execute_laser_engagement`
  when `visibility < 1000m`, while `EngagementEngine.route_engagement` (outside
  Phase 137 file ownership) forwards `humidity` and `precipitation_rate` and
  leaves `execute_laser_engagement`'s default clear-air `visibility` parameter.
- **Shared registry updates**: `docs/remediation-backlog.md`,
  `docs/development-phases-block19.md`, `docs/devlog/index.md`, and `mkdocs.yml`
  are intentionally untouched per swarm ownership and handed to the coordinator
  for sequential landing.

## Review Gates

- **`$validate-conventions`**: CLEAN — zero Python `random`, module-level
  `np.random`, wall-clock, or `print()` violations in touched simulation code;
  typed `TYPE_CHECKING` annotations on public `resolved_escalation_config()` and
  `resolved_dew_config()` accessors; strict Pydantic models with `extra="forbid"`
  and `allow_inf_nan=False`; `ruff check` passed with zero issues.
- **`$audit-determinism`**: DETERMINISTIC — `_update_escalation_state` consumes
  zero RNG draws and iterates deterministically over `ctx.side_names()`;
  `DEWEngine` draws exclusively from injected `RNGManager.get_stream(ModuleId.COMBAT)`
  and deep-copies bit-generator state on capture/restore; all escalation and DEW
  `get_state()` dicts emit sorted keys; both Escalation and DEW pass two-run
  replay equality and fresh mid-execution checkpoint continuation equality.
- **`$validate-data`**: CLEAN — full `scripts/validate_scenario_data.py` and
  single-file `--file` fixture validation both passed with 0 errors and 0
  warnings; dead/retired keys fail validation explicitly.
- **`$evaluate-scenarios`**: CLEAN / EXPECTED IMPROVEMENT — all 6 shipped
  escalation scenarios retain identical winners and victory conditions while now
  publishing real `EscalationLevelChangeEvent`s; DEW fixture achieves real
  `DEWEngagementEvent`s and `blue`/`force_destroyed` victory.
- **`$simplify`**: READY AFTER IN-SCOPE FIXES — tightened `TYPE_CHECKING` return/
  parameter hints on `scenario_config.py` / `scenario_loader.py`, kept
  `drone_provocation` isolated to `STRATEGIC` `_update_escalation` so
  `_update_escalation_state` is strictly RNG-free, and flattened the API test to
  a direct `@pytest.mark.asyncio async def` test. All verification checks were
  rerun cleanly afterwards.
- **`$cross-doc-audit`**: CLEAN — `docs/guide/scenarios.md` Optional Subsystems
  updated without disturbing any `historical_claims.yaml` pinned spans
  (confirmed by `validate_scenario_data.py` 0 claim-digest mismatches), and both
  `validate_docs_links.py` and `mkdocs build --strict` passed.

## Postmortem

- **Scope**: On target — every bullet in REM-050's Required Proof and every
  applicable stage of the Completion Evidence Matrix (`D/L/W/E/X/O/P = Yes`) has
  direct production-path behavioral evidence.
- **Quality**: High — zero dead authored fields remain on `EscalationLadderConfig`
  or `DEWConfig`; every parameter is validated strictly before construction,
  wired into live production execution, verified via controlled A/B and
  absent/disabled controls, and preserved across fresh checkpoint continuation,
  API execution, provenance, data validation, and scenario evaluation.
- **Integration**: Fully proven across `SimulationRuntimeFactory`,
  `ScenarioLoader`, `SimulationEngine`, `SimulationRecorder`, checkpoint/restore,
  FastAPI `POST /api/scenarios/validate` + `POST /api/runs/from-config` +
  `GET /api/runs/{id}` + `GET /api/runs/{id}/events`, `validate_scenario_data.py`,
  and `evaluate_scenarios.py`.
- **New deficits**: None blocking Phase 137. Optional future follow-up (low
  priority): forward runtime atmospheric `visibility` into
  `dew_engine.execute_laser_engagement` inside `combat/engagement.py` when
  visibility-gated laser fog attenuation is expanded.
- **Action items for landing**: Coordinator updates `docs/remediation-backlog.md`
  (mark REM-050 Closed with `D/L/W/E/X/O/P=Yes` and link
  `devlog/phase-137.md#postmortem`), `docs/development-phases-block19.md` (mark
  Phase 137 Complete), and `docs/devlog/index.md` (add Phase 137 entry under
  Block 19).
