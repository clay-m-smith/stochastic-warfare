# Phase 131: Sourced Per-Sensor FOW Detection Covariance and Estimation (REM-044)

- **Status**: Complete (implemented and verified on share worktree starting from `223af16`; shared registry updates listed for coordinator landing)
- **Remediation closed**: REM-044 (`docs/remediation-backlog.md`, Block 15)
- **Checkpoint format**: v119 preserved (`_CHECKPOINT_VERSION == 119`, strictly compatible inside `fog_of_war` `TYPED_ATOMIC` payload)

---

## 1. Objective and Contract

Prior to Phase 131, `stochastic_warfare/detection/intel_fusion.py` and `stochastic_warfare/detection/fog_of_war.py` fabricated generic isotropic range uncertainty (`max(range_m * 0.05, 1.0) / max(probability, 0.01)`) inside Phase 118's detached correlation-safe FOW transaction. That unsourced placeholder:

1. gave every sensor class (fire-control radar, long-range air search radar, thermal sight with laser rangefinder, unaided visual observation, WW2 radar, and passive ESM/hydrophone) the exact same 5% isotropic circle with zero bearing-dependent anisotropy and zero range/bearing correlation;
2. silently leaked ground-truth range through passive bearing-only sensors (`esm_suite`, `passive_sonar`, `sqr19_towed_array`, `hydrophone_ww1`, `hydrophone_ww2`, `laser_warning_receiver`, `uv_maws`);
3. injected an undocumented 1 m floor into short-range and coincident observations while lacking any sensor-level provenance on persisted tracks or privileged targeting exposure.

Phase 131 closes REM-044 with the following contract:

- **Complete sourced catalog coverage**: all **51 catalog sensor YAMLs** (35 base in `data/sensors/*.yaml` and 16 era-specific in `data/eras/*/sensors/*.yaml`) declare a typed, strict `measurement_model` (`44 polar_range_bearing`, `7 bearing_only`, `0 unsupported_positional_fusion`) with units, operating range envelope, range basis (`slant_3d` or `horizontal_enu`), optional range-bearing correlation, and traceable Tier 1 / Tier 2 provenance. `SensorLoader` and `scripts/validate_scenario_data.py` fail closed on missing, out-of-envelope, passive-ranged, or `exact_noise_free` catalog entries.
- **Exact polar-to-ENU UCM covariance & singular-safe Kalman estimation**: `stochastic_warfare/detection/estimation.py` implements exact Unbiased Converted Measurements (UCM) polar-to-ENU covariance with Stein-lemma correlation extension, strict finite symmetric positive-semidefinite (PSD) validation (`validate_psd_covariance_2x2`, `validate_psd_covariance_4x4`), exact azimuth-averaged zero-range handling (`0.5 * sigma_r^2 * I_2`), exact noise-free (`exact_noise_free`) zero-covariance handling via Moore-Penrose pseudoinverse constrained Kalman updates with nullspace consistency gating, and Blackman & Popoli (1999) uniform-operating-envelope line-of-bearing (LOB) modeling for `bearing_only` sensors (zero ground-truth range leakage).
- **Phase 118 FOW transaction & v119 checkpoint integrity**: `intel_fusion.py` and `fog_of_war.py` thread sourced `measurement_model` and effective range bounds through correlation-safe same-epoch batching, rank ranged sensors strictly ahead of `bearing_only` sensors in canonical representative selection, apply sourced covariance to both fused FOW tracks and `ObserverTrackSupportState`, and persist validated `TrackCovarianceProvenance` (including `last_prediction_dt_s` and `process_noise_std_mps2`) inside the v119 `TYPED_ATOMIC` `fog_of_war` payload without bumping `_CHECKPOINT_VERSION`.
- **Privileged provenance exposure with zero `SIDE_FOW` leakage**: `stochastic_warfare/simulation/targeting_exposure.py` exposes `PrivilegedFowTrackCovarianceProvenance` at the privileged storage root (`"privileged_fow_covariance_provenance"`), strictly cross-validated 1-to-1 against `side_fow_associations` and `PublicTrackExposure.position_uncertainty_m`, while leaving `SIDE_FOW` projections completely free of covariance matrices, sensor IDs, polar sigmas, citations, and enemy identities (preserving Phase 128 / REM-041 privacy invariants).

---

## 2. Production Red-to-Green Evidence

Running `data/scenarios/suwalki_gap/scenario.yaml` (seed `42`, 5 ticks via `SimulationRuntimeFactory`) demonstrates the direct production defect before Phase 131 and its resolution after Phase 131:

### Before Phase 131 (`223af16` baseline)
- `blue -> red_sa11_buk_0011` (`esm_suite`): fabricated isotropic `P00 = P11 = 16,262.64 m²`, `P01 = 0.0`, eigenvalue ratio `1.00`, `covariance_provenance = MISSING` (leaked ground-truth range).
- `blue -> red_su27s_0009` (`esm_suite`): fabricated isotropic `P00 = P11 = 274.52 m²`, `P01 = 0.0`, eigenvalue ratio `1.00`, `covariance_provenance = MISSING`.
- `red -> blue_ea18g_0016` (`thermal_sight`): fabricated isotropic `P01 = 0.0`, eigenvalue ratio `1.00`, `covariance_provenance = MISSING`.

### After Phase 131
| Side | Contact | Sensor | Model Kind | `P00` (m²) | `P11` (m²) | `P01` (m²) | Eigenvalue Ratio | RMS (m) | `last_prediction_dt_s` |
|---|---|---|---|---:|---:|---:|---:|---:|---:|
| `blue` | `red_sa11_buk_0011` | `esm_suite` | `bearing_only` | `660,769,118.62` | `3,466,788.99` | `-7,754,295.72` | `195.79` | `25,772.77` | `5.0` |
| `blue` | `red_sa11_buk_0012` | `esm_suite` | `bearing_only` | `660,841,720.66` | `3,390,918.79` | `3,202,120.46` | `195.79` | `25,772.71` | `5.0` |
| `blue` | `red_su27s_0008` | `vvs2_commander_viewer` | `polar_range_bearing` | `0.80` | `619.33` | `10.31` | `985.62` | `24.90` | `5.0` |
| `blue` | `red_su27s_0009` | `esm_suite` | `bearing_only` | `4,147,239.53` | `16,339,341.59` | `-273,377.21` | `3.95` | `4,526.21` | `5.0` |
| `red` | `blue_ea18g_0016` | `thermal_sight` | `polar_range_bearing` | `0.84` | `158.29` | `-0.37` | `188.12` | `12.61` | `5.0` |
| `red` | `blue_f16c_0018` | `thermal_sight` | `polar_range_bearing` | `1.60` | `218.26` | `-0.37` | `136.09` | `14.83` | `0.0` |

Passive `esm_suite` contacts now exhibit authentic elongated LOB ellipses (`195.79:1`) with zero true-range leakage on single-observer tracks and genuine cross-bearing passive triangulation (`4,526 m` RMS) across multiple `ea18g`/`f16c` observers, while `thermal_sight` and `vvs2_commander_viewer` produce crisp anisotropic range-bearing ellipses with full persisted provenance.

---

## 3. Mathematical Model and Military Sourcing

### Mathematical Foundation (`$research-models`)
1. **Correlated Unbiased Converted Measurements (UCM) in clockwise-from-North ENU** (`e = e_o + r_h sin θ`, `n = n_o + r_h cos θ`):
   - Radial standard deviation: $\sigma_r = \sqrt{\sigma_{r,0}^2 + (f_r r_{\text{basis}})^2}$ where $r_{\text{basis}}$ is `slant_3d` or `horizontal_enu` per the sensor's declared `operating_envelope`.
   - With characteristic-function moments $\lambda_1 = e^{-\sigma_\theta^2/2}$ and $\lambda_2 = e^{-2\sigma_\theta^2}$ (Longbin et al., *IEEE Trans. AES* 34(3), 1998; Duan et al., *IEEE Trans. AES* 40(4), 2004; Bar-Shalom et al., *Estimation with Applications to Tracking and Navigation*, Wiley 2001) and Stein's lemma cross-covariance extension for Gaussian polar correlation $\rho \in (-1, 1)$:
     - Radial variance in the local `(u_r, u_θ)` frame:
       $$R_{\parallel} = r^2 (\lambda_1^{-2} - 2) + \tfrac{1}{2}(r^2 + \sigma_r^2)(1 + \lambda_2) + \lambda_1^{-2}\sigma_r^2 - \dots \text{ (exact closed-form UCM local components)}$$
       rotated by $Q(\theta) = \begin{bmatrix}\sin\theta & \cos\theta \\ \cos\theta & -\sin\theta\end{bmatrix}$ into ENU (`_ucm_enu_covariance` in `stochastic_warfare/detection/estimation.py`).
     - In the narrow-angle limit ($\sigma_\theta \ll 1$), UCM converges to the first-order Jacobian $J \operatorname{diag}(\sigma_r^2, \sigma_\theta^2) J^\top$ to `< 1e-4` relative error while remaining strictly accurate and PSD for wide bearing uncertainty ($\sigma_\theta = 15^\circ\text{--}35^\circ$) and strong correlation ($|\rho| \le 0.99$), verified against 200,000-sample deterministic Monte Carlo in `tests/unit/detection/test_sensor_covariance.py`.
2. **Zero horizontal separation (`horizontal_range_m == 0.0`)**:
   - Because `atan2(0, 0)` is geometrically arbitrary, averaging radial error over $\Theta \sim \text{Uniform}[0, 2\pi)$ yields exact isotropic $R = \frac{1}{2}\sigma_r^2 I_2$ ($\operatorname{tr}(R) = \sigma_r^2$, RMS $= \sigma_r$), completely eliminating any hidden 1 m floor while remaining strictly positive definite for any $\sigma_r > 0$.
3. **Exact noise-free (`exact_noise_free`, disallowed in catalog YAMLs)**:
   - Produces $R = 0_{2\times 2}$. `StateEstimator.update` uses closed-form 2×2 symmetric eigendecomposition and Moore-Penrose pseudoinverse $K = P H^\top S^+$ with nullspace consistency checks (rejecting contradictory zero-variance observations via gating or fail-closed `ValueError` when gating is disabled) and Joseph stabilized covariance update $P^+ = (I - KH) P (I - KH)^\top + K R K^\top$.
4. **Passive `bearing_only` uniform-operating-envelope LOB model** (Blackman & Popoli, *Design and Analysis of Modern Tracking Systems*, Artech House 1999, §5.2.3):
   - Uses only observer position, bearing $\theta$, and effective operating range bounds $[r_{\min}, r_{\max}]$: midpoint $\bar{r} = \frac{1}{2}(r_{\min} + r_{\max})$ and uniform radial standard deviation $\sigma_{r,\text{LOB}} = (r_{\max} - r_{\min}) / \sqrt{12}$ inside the exact UCM formula with sourced $\sigma_\theta$.
   - Leaks **zero** ground-truth range ($r_{\text{true}}$ never enters position mean or covariance), guarantees Mahalanobis distance $d^2 \le 3.0 < 9.21$ across the full operating envelope so multi-observer passive triangulation and radar handover pass gating cleanly, and is strictly outranked by ranged sensors (`rank tier 0 < tier 1`) in same-epoch canonical representative selection.

### Military Technical Sources (`$research-military`)
Every one of the 51 catalog sensor YAMLs carries a Tier 1 or Tier 2 citation in `measurement_model.provenance`:

- **Modern fire-control, fighter, AWACS, maritime, and ground radars**: Skolnik, *Radar Handbook* (3rd ed., McGraw-Hill, 2008); Barton, *Modern Radar System Analysis* (Artech House, 1988, Ch. 7); NAWCWD TP 8347, *Electronic Warfare and Radar Systems Engineering Handbook* (4th ed., 2013).
- **Modern EO/IR, thermal sights, laser rangefinders, NVG, visual**: U.S. Army TM 9-2350-264-10 (M1 LRF ±10 m); U.S. Army TC 3-22.9 / FM 3-22.10 & Army Research Institute (unaided eye 20–25% range estimation error, binoculars/optics 10–15% stadiametric error); NAWCWD TP 8347 (EO/IR angular resolution).
- **Passive ESM, RWR, LWR, UV-MAWS**: NAWCWD TP 8347 (ESM DF/AoA 1.5–5°, LWR 3–5°, UV-MAWS 2–3°) — all classified `bearing_only`.
- **Active & passive sonar / hydrophones**: Urick, *Principles of Underwater Sound* (3rd ed., McGraw-Hill, 1983, Ch. 1, 3, 12) — active sonar as `polar_range_bearing`; `passive_sonar`, `sqr19_towed_array`, `hydrophone_ww1`, `hydrophone_ww2` classified `bearing_only`.
- **Historical WW2 / WW1 / Napoleonic / Ancient sensors**: U.S. War Department TM 11-1324 / TM 11-1524 & MIT Radiation Laboratory Series Vol. 1 (SCR-584: 25 yd = 22.9 m range, 1 mil ≈ 0.06° azimuth); U.S. Navy FTP 217 (fire-control radar accuracies); Admiralty Handbook of Radar Type 271 (250 yd = 229 m, 2.0°); WW1 Field Survey Companies / Bragg sound ranging & flash spotting manuals (25–30 m operational localization); historical optical/visual scouting baselines.

---

## 4. Implementation Summary

### Files Modified / Added (68 files, strictly within Phase 131 ownership)
- **Catalog data (51 sensor YAMLs)**: all 35 files in `data/sensors/*.yaml` + all 16 files in `data/eras/{ancient_medieval,napoleonic,ww1,ww2}/sensors/*.yaml`.
- **Core detection & estimation**:
  - `stochastic_warfare/detection/sensors.py`: typed discriminated union `SensorMeasurementModel` (`PolarRangeBearingMeasurementModel`, `BearingOnlyMeasurementModel`, `ExactNoiseFreeMeasurementModel`, `UnsupportedPositionalMeasurementModel`), `MeasurementOperatingEnvelope`, `MeasurementModelProvenance`, `SensorDefinition` cross-validation, fail-closed `SensorLoader.load_definition`.
  - `stochastic_warfare/detection/estimation.py`: `UnsupportedSensorCovarianceError`, `validate_psd_covariance_2x2`, `validate_psd_covariance_4x4`, `ConvertedPolarMeasurement`, `TrackCovarianceProvenance`, `_ucm_enu_covariance`, `convert_polar_measurement_to_enu`, `Track.covariance_provenance` serialization, singular-safe pseudoinverse `StateEstimator.update`.
  - `stochastic_warfare/detection/intel_fusion.py`: replaced `_sensor_fusion_uncertainty` with `convert_polar_measurement_to_enu`, added `measurement_model` / `effective_min_range_m` / `effective_max_range_m` to `SensorFusionCandidate`, tier-aware canonical `representative_rank`, persisted `TrackCovarianceProvenance` on creation/update/replacement, 4×4 PSD staging validation.
  - `stochastic_warfare/detection/fog_of_war.py`: wired sensor `measurement_model` and effective ranges into `SensorFusionCandidate` and `ObserverTrackSupportState`, updated `_FOWFusionAccumulator` to rank by `(representative_rank, preimage)` and allow exact zero variance, updated `_TRACK_STATE_KEYS` and `stage_state()` to require and cross-validate `covariance_provenance` against `reporting_sensors`, contact chronology, `hits`, and `EstimationConfig.process_noise_std`.
- **Privileged exposure & validator**:
  - `stochastic_warfare/simulation/targeting_exposure.py`: added `PrivilegedFowTrackCovarianceProvenance` at the privileged root (`"privileged_fow_covariance_provenance"`), strict 1-to-1 binding against `side_fow_associations` and `PublicTrackExposure.position_uncertainty_m`, backward-compatible decoding for pre-131 v118 fixtures, and zero `SIDE_FOW` leakage.
  - `scripts/validate_scenario_data.py`: added `validate_sensor_catalogs()`, `validate_sensor_yaml()`, `--sensors-only`, and `--file` dispatch for sensor YAMLs.
- **Tests & Docs**:
  - Added `tests/unit/detection/test_sensor_covariance.py` (33 unit tests covering catalog schema, UCM math vs Jacobian & 200k-sample Monte Carlo, rotation equivariance, PSD extremes, zero-range without 1 m fudge, exact noise-free pseudoinverse + `IntelFusionEngine`/`_FOWFusionAccumulator`, passive LOB non-leakage & triangulation, canonical ranking, fail-closed rejection).
  - Added `tests/integration/detection/test_fow_sensor_covariance.py` (17 production-path tests via `SimulationRuntimeFactory` / `SimulationEngine` covering stationary distinct-sensor comparison, crossing & accelerating targets with `dt` and `process_noise_std` controls, zero-range coincident contact, gated replacement + coasting/loss + reordered timestamp rejection, `suwalki_gap` passive `bearing_only` + parallel vs sequential determinism, ranged-outranks-bearing-only, fresh & in-place v119 checkpoint continuation + 8-case atomic corruption matrix, privileged vs `SIDE_FOW` targeting exposure & 6-case tamper matrix, and `validate_scenario_data.py`).
  - Updated synthetic fixtures in `tests/unit/detection/{test_contact_state,test_correlation_safe_fusion,test_fow_observer_support,test_fow_receipts,test_intel_fusion,test_noncoplanar_geometry}.py` and `tests/integration/detection/test_observer_support_continuation.py`.
  - Synced `docs/specs/fog-of-war-contact-continuation.md` and authored `docs/devlog/phase-131.md`.

---

## 5. Scenario Evaluation Comparison (`$evaluate-scenarios`)

All 7 non-benchmark FOW-enabled campaign scenarios were evaluated with `scripts/evaluate_scenarios.py --seed 42 --no-details` on clean baseline `223af16` (`/tmp/phase131-baseline/*.json`) and after Phase 131 (`/tmp/phase131-after/*.json`):

| Scenario | Ticks | Casualties | Engagements | Moved | Issues | Delta vs `223af16` |
|---|---:|---:|---:|---:|---:|---|
| `suwalki_gap` | 51 | 16 | 65 | 13/39 | 0 | **Exact match** (zero outcome drift) |
| `taiwan_strait` | 49 | 11 | 24 | 14/32 | 0 | **Exact match** (zero outcome drift) |
| `korean_peninsula` | 1275 | 19 | — | — | 0 | **Exact match** (zero outcome drift) |
| `gulf_war_ew_1991` | 4320 | 24 | 163 | 80/104 | 0 | **Exact match** (zero outcome drift) |
| `bekaa_valley_1982` | 46 | 8 | 48 | 46/65 | 0 | **Exact match** (zero outcome drift) |
| `calibration_air_ground` | 120 | 10 | 14 | 14/16 | 0 | **Exact match** (zero outcome drift) |
| `calibration_urban_cbrn` | 82 | 3 | 32 | 14/14 | 0 | **Exact match** (zero outcome drift) |

All 7 scenarios report `OK` with zero semantic outcome regressions, zero extra RNG consumption, and zero new issues.

---

## 6. Review Gates (`$simplify`, `$validate-conventions`, `$audit-determinism`, `$cross-doc-audit`)

- **`$simplify`**: Consolidated triplicated 4×4 symmetric PSD covariance validation across `intel_fusion.py`, `fog_of_war.py`, and `targeting_exposure.py` into one shared `validate_psd_covariance_4x4` helper in `estimation.py` (removing `numpy` import from `targeting_exposure.py` and net `-47` duplicated lines), and confirmed zero dead `_sensor_fusion_uncertainty` / generic fallback helpers remain.
- **`$validate-conventions` & `$audit-determinism`**: Static audit across all 5 modified production modules confirmed zero Python `random`, zero module-level `np.random`, zero wall-clock calls (`time.time`/`monotonic`/`perf_counter`/`datetime.now`), zero `print()`, and zero extra detection RNG draws. Parallel vs sequential `suwalki_gap` execution (`enable_parallel_detection=True` vs `False`) produced identical FOW state, RNG state, recorder state, and clock state.
- **`$cross-doc-audit`**: Synced `docs/specs/fog-of-war-contact-continuation.md` track-key documentation and Phase 131 status note, and verified zero drift against `data/validation/historical_claims.yaml`.

---

## 7. Completion Evidence Matrix

| Dimension | Status | Exact Verification Locator |
|---|:---:|---|
| `D` (Declared) | **Yes** | `stochastic_warfare/detection/sensors.py` (`SensorMeasurementModel`, `PolarRangeBearingMeasurementModel`, `BearingOnlyMeasurementModel`, `ExactNoiseFreeMeasurementModel`, `UnsupportedPositionalMeasurementModel`); `stochastic_warfare/detection/estimation.py` (`ConvertedPolarMeasurement`, `TrackCovarianceProvenance`); `stochastic_warfare/simulation/targeting_exposure.py` (`PrivilegedFowTrackCovarianceProvenance`). |
| `L` (Loaded) | **Yes** | All 51 sensor YAMLs (`data/sensors/*.yaml`, `data/eras/*/sensors/*.yaml`) loaded strictly via `SensorLoader` and `scripts/validate_scenario_data.py` (`test_all_51_catalog_sensor_yamls_have_sourced_measurement_models`, `test_validate_scenario_data_sensor_catalog_and_single_file_fail_closed`). |
| `W` (Wired) | **Yes** | `stochastic_warfare/detection/fog_of_war.py` (`_execute_update_with_receipt`, `_FOWFusionAccumulator`, `ObserverTrackSupportState`) -> `stochastic_warfare/detection/intel_fusion.py` (`_validate_sensor_fusion_candidate`, `_submit_prevalidated_detached_sensor_fusion_with_outcome`) -> `stochastic_warfare/detection/estimation.py` (`convert_polar_measurement_to_enu`, `StateEstimator`). |
| `E` (Enabled/Disabled) | **N/A** | Sourced per-sensor covariance is a mandatory invariant of all FOW positional fusion with no optional disable toggle; FOW-disabled empty-view behavior remains verified in `tests/integration/checkpoint/test_fog_of_war_contacts.py` and `test_production_targeting_exposure_exposes_privileged_covariance_without_side_fow_leak`. |
| `X` (Exercised) | **Yes** | `tests/integration/detection/test_fow_sensor_covariance.py` (stationary, crossing, accelerating, zero-range, gated replacement, coasting/loss, reordered timestamp, `suwalki_gap` passive `bearing_only`, ranged-vs-bearing-only, parallel vs sequential determinism through `SimulationRuntimeFactory` / `SimulationEngine`). |
| `O` (Observable Outcome) | **Yes** | `test_production_stationary_distinct_sensors_yield_distinct_anisotropic_covariances`, `test_production_crossing_and_accelerating_targets_respect_dt_and_process_noise`, `test_suwalki_gap_production_bearing_only_and_parallel_determinism`, and Section 2 `suwalki_gap` before/after evidence proving distinct anisotropic covariances, passive LOB non-leakage/triangulation, and `process_noise_std` tracking effects. |
| `P` (Persisted / Exposed) | **Yes** | `test_production_v119_checkpoint_fresh_and_inplace_continuation_exact`, `test_production_v119_checkpoint_covariance_corruption_rejects_atomically_with_retry` (8 mutations), `tests/integration/checkpoint/test_fog_of_war_contacts.py`, and `test_production_targeting_exposure_exposes_privileged_covariance_without_side_fow_leak` (privileged root provenance + 6 tamper checks + `SIDE_FOW` non-leakage). |

---

## 8. Exact Verification Commands, Results, and Exclusions

All commands run in the prepared `.venv` with `uv run --no-sync`:

1. `uv run --no-sync pytest tests/unit/detection/ tests/integration/detection/ tests/integration/checkpoint/test_fog_of_war_contacts.py tests/unit/simulation/test_targeting_exposure.py tests/api/test_targeting_exposure.py tests/api/test_replay_authorization_production.py tests/unit/data/test_catalog_loading.py tests/unit/data/test_directed_energy_catalog.py tests/validation/scenarios/test_catalog_contract.py -q --tb=short`
   -> **1246 passed in 216.80s (0:03:36)** (0 failed, 0 skipped); final re-run of `uv run --no-sync pytest tests/unit/detection/test_sensor_covariance.py tests/integration/detection/test_fow_sensor_covariance.py -q --tb=short` after reviewer fixes -> **50 passed** (verified clean before commit).
2. `uv run --no-sync ruff check stochastic_warfare/detection/sensors.py stochastic_warfare/detection/estimation.py stochastic_warfare/detection/intel_fusion.py stochastic_warfare/detection/fog_of_war.py stochastic_warfare/simulation/targeting_exposure.py scripts/validate_scenario_data.py tests/unit/detection/test_sensor_covariance.py tests/unit/detection/test_contact_state.py tests/unit/detection/test_correlation_safe_fusion.py tests/unit/detection/test_fow_observer_support.py tests/unit/detection/test_fow_receipts.py tests/unit/detection/test_intel_fusion.py tests/unit/detection/test_noncoplanar_geometry.py tests/integration/detection/test_observer_support_continuation.py tests/integration/detection/test_fow_sensor_covariance.py`
   -> **All checks passed!**
3. `uv run --no-sync python scripts/validate_scenario_data.py`
   -> **PASSED** (`51 sensor definitions (35 base, 16 era): 44 polar_range_bearing, 7 bearing_only, 0 unsupported_positional_fusion`; 184 units, 442/442 registry keys, 11 constellations, 3 ASAT weapons, 52 scenarios, 8388/8388 initial units, 1128/1128 overrides, 0 historical-claim deficits, 0 errors, 0 warnings).
4. `uv run --no-sync python scripts/validate_test_evidence.py`
   -> **exit 0** (`585` annotated definitions, `509` annotation scopes, `155` `behavioral_oracle`, `376` `structural_only`).
5. `uv run --no-sync python scripts/validate_docs_links.py`
   -> **exit 0** (`{"invalid_diagnostic": true, "invalid_exit_code": 1, "valid_exit_code": 0}`).
6. `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase131-docs-site`
   -> **exit 0** (`Documentation built in 3.24 seconds`).
7. `git diff --check 223af16..HEAD`
   -> **exit 0**.

**Explicit Exclusions**: Full disjoint repository pytest partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), `terrain`, `benchmark-policy`, frontend `npm` checks, and Monte Carlo statistical calibration studies were not run in this worker slice.

---

## 9. Residual Limitations

- `stochastic_warfare/detection/sonar.py:206` (outside Phase 131's strict file ownership) retains a standalone helper `range_unc = range_m * 0.05` that is not called by the production FOW positional fusion transaction (`fog_of_war.py` / `intel_fusion.py`); live submarine/ASW FOW tracks go through `convert_polar_measurement_to_enu` using the sourced `active_sonar`, `passive_sonar`, `sqr19_towed_array`, `hydrophone_ww1`, and `hydrophone_ww2` YAML models.
- `api/schemas.py` and `api/routers/runs.py` (outside Phase 131's strict file ownership) validate and preserve `"privileged_fow_covariance_provenance"` at the privileged storage root through `decode_stored_targeting_exposure()` without changing existing `ReplayFrame` HTTP response schemas; exposing covariance provenance fields directly on the HTTP `ReplayFrame` model remains optional API follow-up if needed by privileged UI views.
- Existing pre-Phase-131 stored frames (`targeting_exposure_schema_version: 118`) and mock unit-test view owners lacking `covariance_provenance` continue to decode cleanly, while live `FogOfWarManager` capture and any stored frame carrying `"privileged_fow_covariance_provenance"` fail closed on missing or tampered entries.

---

## Postmortem

### What Went Well
- Grounding the math in exact correlated UCM equations (`Longbin et al. 1998`, `Duan et al. 2004`, `Bar-Shalom et al. 2001`) plus Blackman & Popoli's (1999) bounded-range LOB model avoided both narrow-angle linearization collapse at wide bearing uncertainty and ground-truth range leakage on passive ESM/sonar sensors — and immediately yielded realistic passive cross-bearing triangulation in live `suwalki_gap` runs.
- Enforcing strict schema coverage across all 51 base and era sensor YAMLs inside `SensorLoader` and `scripts/validate_scenario_data.py` caught every passive-sensor and envelope edge case at load time without hiding any generic fallback or 1 m floor.
- Preserving strict v119 checkpoint compatibility (`_CHECKPOINT_VERSION == 119`) and keeping `"privileged_fow_covariance_provenance"` strictly at the privileged storage root preserved 100% compatibility with existing checkpoint, targeting exposure, API replay authorization, and `SIDE_FOW` privacy suites.

### Surprises and Course Corrections
- **Passive ESM in live FOW scenarios**: Early inspection showed `suwalki_gap` (45 `esm_suite` detections in 20 ticks) and `taiwan_strait` (488 `esm_suite` detections in 20 ticks) actively rely on `esm_suite` detections where `core/performance_receipts.py` requires `fusion.position_measurement_candidates == detection.successes`. Modeling `bearing_only` via Blackman & Popoli's uniform-operating-envelope LOB model satisfied both zero true-range leakage and exact receipt/contact conservation without touching `performance_receipts.py`.
- **Single-hit vs multi-observer passive anisotropy**: In `suwalki_gap`, multi-observer passive `esm_suite` detections triangulated `red_su27s_0009` from ~57 km LOB uncertainty down to ~4.5 km RMS (`3.95:1` posterior ratio vs `> 195:1` single-observation measurement ratio), validating real multi-observer bearing-only fusion in production.
- **Triplicated 4×4 PSD checks**: The `$simplify` pass spotted identical 4×4 symmetry/eigenvalue blocks across `intel_fusion.py`, `fog_of_war.py`, and `targeting_exposure.py`, which were cleanly consolidated into `validate_psd_covariance_4x4` in `estimation.py`.

### Guardrails for Future Phases
- Never hardcode `catalog_revision` digests in tests; editing any `data/sensors/*.yaml` file legitimately updates the dynamic catalog digest.
- Any new sensor YAML added under `data/sensors/` or `data/eras/*/sensors/` must declare a sourced `measurement_model` (never `exact_noise_free`), and passive `ESM` / `PASSIVE_SONAR` sensors must declare `bearing_only` or `unsupported_positional_fusion`.
- Never project `TrackCovarianceProvenance`, 4×4 covariance matrices, reporting sensor IDs, or citations into `SIDE_FOW` snapshots.
