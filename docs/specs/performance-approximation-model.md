# Performance-Approximation Model Specification (Phase 141 / REM-054)

**Status**: Implemented and verified in Phase 141 (`REM-054`).
**Supersedes**: None (extends [performance-flag-semantic-integrity.md](performance-flag-semantic-integrity.md) without modifying or reinterpreting the immutable Phase 118 v7 record).
**Governance**: Paired production acceptance study `phase141-performance-semantics-v1` (frozen before execution on fresh seeds `14100..14115`, strictly disjoint from all 68 burned v3–v7 seeds in `evidence/full:data/validation/performance_semantics/phase118.yaml`).

---

## 1. Purpose and Scope

Phase 118 v7 (`bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`) validated three exact execution optimizations (`enable_detection_culling`, `enable_soa`, `enable_parallel_detection`) and recorded honest negative semantic verdicts (`FAIL`) for the two model-fidelity approximations (`enable_scan_scheduling`, `enable_lod`), causing all live production boundaries to fail closed with `unsupported_failed_semantic_validation`.

By baseline revision `fb8f538`, prerequisite physics and state-ownership remediations have landed on `main`:

- `REM-044`: Sourced sensor-specific polar-to-ENU Unbiased Converted Measurement (UCM) and bearing-only line-of-bearing (LOB) covariance with `TrackCovarianceProvenance`.
- `REM-042` / `REM-043`: Director/mount-aware and availability-aware tactical targeting.
- `REM-035` / `REM-051`: Multi-battle isolation and battle-scoped scan history.
- `REM-047a`: Authored `thermal_sight` loadouts and initial headings on `m1a1` / `m3a2_bradley`.

This specification defines the sourced mathematical redesign of `enable_scan_scheduling` and `enable_lod`, the predeclared frozen fresh-seed acceptance study `phase141-performance-semantics-v1`, the checkpoint compatibility invariants (`_CHECKPOINT_VERSION == 119`, `PERFORMANCE_RECEIPT_SCHEMA_VERSION == 2`), and the honest re-enablement boundary.

---

## 2. Diagnostic Analysis of the Five v7 Failure Mechanisms on `fb8f538`

All diagnostics below were executed strictly on burned diagnostic seeds from `phase118.yaml` (`excluded_diagnostic_seeds` — never reused in acceptance).

### 2.1 Empty-Sweep First-Ready Burn (Scan Scheduling)
Under Phase 118's cadence rule, each newly registered attachment started with `native_pending_ready = True`, scanned on tick 1 (`ordinal = 0`), and unconditionally cleared `native_pending_ready = False` even when the sweep produced zero detections (e.g., `blue_f16c_0004/0005` initially facing North with a 120° FOV before turning toward East, or `red_sa11_buk_0008/0009` prior to line-of-sight). Residue-0 attachments were then deferred on tick 2 (`ordinal = 1`) — the exact first interval enemy units entered sensor coverage — causing delayed standoff holding, missed initial engagements, and downstream combat-RNG divergence.

### 2.2 Native-Ready vs. Deferred-Support Blind-Zone Asymmetry (Scan Scheduling)
`BattleManager._targeting_contacts` (`stochastic_warfare/simulation/battle.py`) checked `distance_m > reach_m` for `ContactSource.FOW_OBSERVER_TRACK_SUPPORT` but omitted `distance_m < float(attachment.sensor.definition.min_range_m)`. When an aircraft closed inside a radar's minimum eclipsing range (e.g., `apg68_radar.min_range_m = 500.0 m`), the native-ready control rejected detection with `PRE_RNG_BELOW_MIN_RANGE` (`NO_CONTACT`), whereas a deferred scan-scheduling tick erroneously granted `FOW_OBSERVER_TRACK_SUPPORT` firing authority inside the radar blind zone.

### 2.3 False Maneuver Gating on Confirmed Aerial Tracks (Scan Scheduling)
`StateEstimator` (`stochastic_warfare/detection/estimation.py`) uses a quiescent ground-vehicle process noise default `process_noise_std = 5.0 m/s²` (~0.5g) with a 99% 2-DOF chi-squared gate `gating_threshold_chi2 = 9.21`. When a confirmed fighter track (`blue_f16c_0004` executing normal ~2g orbit turns, $|y| \approx 240\text{–}380\text{ m}$) produced Mahalanobis innovation $d^2 \in [9.8, 25.7] > 9.21$, `StateEstimator.update()` rejected the observation and `IntelFusionEngine` destroyed the confirmed track (`hits >= 3`, $P_{pv} \neq 0$) and replaced it with a fresh 1-hit `TENTATIVE` track ($P_{pv} = 0$, $P_{vv} = \mathrm{diag}(100, 100)$). Because control ($\Delta t = 5\text{ s}$) and scheduled ($\Delta t = 10\text{ s}$) trajectories crossed $d^2 = 9.21$ on different ticks before the last SAM was disabled, one run ended on `hits = 1` and the other on `hits >= 4`, creating a `0.29–0.42` relative Frobenius covariance jump even when position covariances agreed within `1–5%` and event sequences were identical (`0.0000`). By contrast, analytical steady-state 5 s vs. 10 s `REM-044` Kalman covariance difference is `0.1213` (`apg68_radar`) and `0.1343` (`ground_air_defense_fire_control_radar`), well inside the frozen `0.2500` budget.

### 2.4 Unaged Tentative Contacts (LOD & Scan Scheduling)
`StateEstimator.manage_tracks()` promoted `TENTATIVE -> CONFIRMED` when `hits >= confirmation_threshold` and aged `CONFIRMED -> COASTING -> LOST`, but had **no timeout branch for `TENTATIVE` tracks**. Unconfirmed single-hit ESM tracks (e.g., `blue_ea18g`'s `esm_suite` bearing-only contact with RMS ~57.9 km after `ea18g` was destroyed on tick 4) remained frozen indefinitely rather than expiring when `dt > coast_timeout_s` (unlike `IntelFusionEngine._imint_status`, which already enforces `age_s <= coast_timeout_s` for `TENTATIVE`).

### 2.5 Armed-Only LOD Promotion vs. Bearing-Only ESM Observability (LOD)
In `suwalki_gap`, every armed unit starts within 3,000 m of enemy forces (`UnitLodTier.ACTIVE`), leaving only the two unarmed EW aircraft (`blue_ea18g_0016`, `blue_ea18g_0017`, `max_weapon_range = 0`) in `UnitLodTier.NEARBY` (`period = 5`, 25 s sampling). Each `ea18g` carries two sensors:
- `esm_suite` (360° passive ESM, `bearing_only` LOB, 200 km): actively detects enemy SAMs and fighters from tick 1.
- `apg68_radar` (120° forward-facing radar, 150 km): produces zero witnesses on `ea18g` until orientation changes.

Because `BattleManager._lod_witness_promotions` only promoted armed observers (`max_weapon_range > 0`), `ea18g`'s `esm_suite` was sampled at 1/5th rate (`dt = 25 s` vs. `5 s`). Under `REM-044`'s sourced bearing-only Fisher information accumulation, reducing LOB update rate by $5\times$ scales posterior variance $P_N \approx (P_0^{-1} + \sum_{k=1}^{N} H^T R_k^{-1} H)^{-1}$ by $\sim 3.5\text{–}4\times$, producing Frobenius relative covariance error `0.83–5.99 >> 0.50`. Conversely, promoting the entire `ea18g` unit to `ACTIVE` eliminates `ea18g`'s `apg68_radar` `NEARBY` deferrals on `suwalki_gap` even though `apg68_radar` is not tracking any targets.

---

## 3. Sourced Mathematical Model

### 3.1 Authoritative References (Tier 1)
1. **Blackman, S. & Popoli, R. (1999)**, *Design and Analysis of Modern Tracking Systems*, Artech House:
   - §4.2–§4.4: Maneuver detection, constant-velocity acceleration bounds (Table 4.1), and adaptive gate expansion for confirmed maneuvering targets.
   - §6.3: $M/N$ track initiation logic, confirmation revisit scheduling on unconfirmed (`TENTATIVE`) tracks, and finite tentative track deletion timeout.
   - §15.4: Multifunction / fire-control radar transition from search/acquisition through confirmation revisit to track-maintenance cadence.
2. **Bar-Shalom, Y., Li, X. R. & Kirubarajan, T. (2001)**, *Estimation with Applications to Tracking and Navigation*, Wiley:
   - §5.2–§5.7: Discrete white-noise acceleration (DWNA) Kalman filter and 2-DOF $\chi^2$ innovation gating.
   - §11.2.1: Two-level maneuver-envelope gating distinguishing physical target maneuvers from uncorrelated outlier jumps.
3. **Bar-Shalom, Y., Willett, P. K. & Tian, X. (2011)**, *Tracking and Data Fusion: A Handbook of Algorithms*, YBS Publishing:
   - §3.2: Track initiation/confirmation dwell and passive bearing-only Fisher information scaling with sample cadence.
4. **Skolnik, M. I. (2008)**, *Radar Handbook* (3rd ed.), McGraw-Hill:
   - §1.5: Acquisition-to-track confirmation revisit.
   - §2.6–§2.7: Minimum detectable range (eclipsing blind zone $R_{\min}$).
5. **Koopman, B. O. (1980)**, *Search and Screening*, Pergamon Press:
   - §2.1–§2.3: Discrete-glimpse search detection model (single-glimpse detection probability $P_d$ per admitted radar sweep; exact indexed Philox RNG block preservation on admitted sweeps without altering physical weapon or sensor detection equations).
6. **Lerro, D. & Bar-Shalom, Y. (1993)**, *IEEE Trans. Aerospace and Electronic Systems*, 29(3):1015–1022 — Unbiased Converted Measurements (UCM) for polar-to-Cartesian measurement covariance (preserved verbatim from `REM-044`).
7. **Salmon, J. K., Moraes, M. A., Dror, R. O. & Shaw, D. E. (2011)**, *Proc. SC '11* — Philox counter-based indexed PRNG (preserved verbatim for FOW detection and identification adjudication).

### 3.2 Component Equations and Dimensional Invariants

#### 3.2.1 Tentative Track Aging (`estimation.py`, `fog_of_war.py`)
For every track $i$ at logical time $t$ with last update time $t_i$ and elapsed age $\Delta t_i = t - t_i \ge 0$ (units: $\text{s}$):

$$
\text{if } \mathrm{status}_i = \text{TENTATIVE}: \quad
\begin{cases}
\mathrm{status}_i \leftarrow \text{CONFIRMED} & \text{if } h_i \ge M_{\text{confirm}}, \\
\mathrm{status}_i \leftarrow \text{LOST} & \text{else if } \Delta t_i > \tau_{\text{coast}},
\end{cases}
$$

where $M_{\text{confirm}} = \text{confirmation\_threshold}$ (default `3`, dimensionless) and $\tau_{\text{coast}} = \text{coast\_timeout\_s}$ (default `300.0 s`). Tracks transitioning to `LOST` are deleted identically to lost coasting tracks. Checkpoint restoration in `FogOfWarManager.stage_state()` enforces the matching bound $\Delta t_i \le \tau_{\text{coast}}$ for any retained ordinary `TENTATIVE` contact.

#### 3.2.2 Two-Level Confirmed-Track Maneuver Gate (`estimation.py`)
Let $x = [p_E, p_N, v_E, v_N]^T$, $H = [I_2 \;\; 0_{2\times 2}]$, quiescent predicted covariance $P \in \mathbb{R}^{4\times 4}$ (propagated under $q_0 = \text{process\_noise\_std}$, default `5.0 m/s²`), measurement $z \in \mathbb{R}^2$, measurement covariance $R \in \mathbb{R}^{2\times 2}$, innovation $y = z - Hx$ (units: $\text{m}$), and quiescent innovation covariance $S = H P H^T + R$ (units: $\text{m}^2$).

1. **Quiescent gate** (all tracks, preserving all existing single-hit and unit-test contracts):
   $$d^2 = y^T S^{+} y \le \gamma, \qquad \gamma = \chi^2_{2, 0.99} = 9.21.$$
2. **Confirmed-track maneuver gate** (Bar-Shalom et al. 2001 §11.2.1; Blackman & Popoli 1999 §4.4):
   Triggered **only** when `enable_gating=True`, $d^2 > \gamma$, the track is already established ($h_i \ge M_{\text{confirm}}$), $\Delta t = t_{\text{obs}} - t_i > 0$, and $q_{\text{man}} > q_0$ (default $q_{\text{man}} = \text{maneuver\_process\_noise\_std} = 40.0\text{ m/s}^2 \approx 4g$, tactical aircraft turn envelope).
   Define the symmetric PSD maneuver process-noise increment (units: $\text{m}^2$ in the upper-left $2\times 2$ block):
   $$\Delta Q_{\text{man}}(\Delta t) = Q(\Delta t; q_{\text{man}}) - Q(\Delta t; q_0) = \left(q_{\text{man}}^2 - q_0^2\right) \Gamma(\Delta t)\Gamma(\Delta t)^T,$$
   where $\Gamma(\Delta t) = \begin{bmatrix} \frac{1}{2}\Delta t^2 I_2 \\ \Delta t I_2 \end{bmatrix}$.
   Form the maneuver innovation covariance and normalized distance:
   $$S_{\text{man}} = \tfrac{1}{2}\left(S_{\text{raw}} + S_{\text{raw}}^T\right), \quad S_{\text{raw}} = H\left(P + \Delta Q_{\text{man}}(\Delta t)\right)H^T + R, \qquad d^2_{\text{man}} = y^T S_{\text{man}}^{+} y.$$
   - If $d^2_{\text{man}} \le \gamma$: the observation is kinematically consistent with a physical maneuver of the confirmed target; accept the measurement through the standard stabilized Joseph-form Kalman update using the quiescent covariance $P$ (preserving `TrackCovarianceProvenance.process_noise_std_mps2 == q_0` and preventing covariance blowup between 5 s and 10 s cadences).
   - If $d^2_{\text{man}} > \gamma$: reject the measurement (preserving track replacement on uncorrelated multi-kilometer jumps such as $10\text{ km}$ where $d^2_{\text{man}} \gg 9.21$).

**Dimensional check**: $[q_{\text{man}}^2 \Delta t^4] = (\text{m/s}^2)^2 \cdot \text{s}^4 = \text{m}^2 = [S] = [R]$; $[y^T S_{\text{man}}^+ y] = \text{m}^2 / \text{m}^2 = 1$ (dimensionless).

#### 3.2.3 Native-Ready vs. Deferred-Support Blind-Zone Symmetry (`battle.py`)
In `BattleManager._targeting_contacts`, a retained `ObserverTrackSupportState` candidate for attachment $a$ at slant distance $r$ (`distance_m`) and effective reach $R_{\text{eff}}$ (`reach_m`) is admissible only if:

$$R_{\min}(a) \le r \le R_{\text{eff}}(a), \qquad R_{\text{eff}}(a) > 0,$$

where $R_{\min}(a) = \text{float}(a.\text{sensor}.\text{definition}.\text{min\_range\_m}) \ge 0$ (units: $\text{m}$), matching `DetectionEngine`'s `PRE_RNG_BELOW_MIN_RANGE` gate symmetrically.

#### 3.2.4 Observation-Driven Acquisition & Confirmation-Revisit Native Cadence (`cadence.py`, `battle.py`)
For each operational attachment $a$ with authored native period $T_a = \text{native\_period} > 1$ that was **admitted** (`disposition == ADMITTED`) on tactical interval ordinal $k$, inspect strictly observer-local committed outputs of interval $k$:
- Let $W_k(a)$ be the set of detection witnesses emitted by attachment $a$ in interval $k$.
- For each witness $w \in W_k(a)$ targeting enemy $j$ on reporting side $s$, let $\mathrm{status}_k(s, j)$ be the committed post-fusion `TrackStatus` of contact $j$ in side $s$'s world view.

Post-observation readiness for interval $k + 1$ is staged atomically inside `TacticalCadenceScheduler.stage_observation_readiness(plan, ...)` prior to `prepare_interval_commit`:

$$
\text{native\_pending\_ready}_{k+1}(a) =
\begin{cases}
\text{True} & \text{if } W_k(a) = \emptyset \quad \text{(Search / Acquisition mode)}, \\
\text{True} & \text{if } \exists w \in W_k(a) : \mathrm{status}_k(s, j_w) = \text{TENTATIVE} \quad \text{(Confirmation Revisit)}, \\
\text{False} & \text{otherwise} \quad \text{(Steady-state Track Maintenance on phase residue } \phi_a \text{ mod } T_a\text{)}.
\end{cases}
$$

Properties:
- **Zero ground-truth leakage**: depends exclusively on attachment $a$'s own committed FOW witnesses and side $s$'s committed FOW world view.
- **Exact phase preservation**: `native_next_due`, `native_phase_residue`, `native_assignment_ordinal`, and `native_phase_assignments_sha256` are never altered.
- **Bounded work**: once every contact witnessed by attachment $a$ reaches `CONFIRMED`, `native_pending_ready` clears to `False` and attachment $a$ defers on off-phase intervals ($k' \not\equiv \phi_a \pmod{T_a}$), executing genuine period-$T_a$ deferrals and recoveries with `ObserverTrackSupportState` continuity.

#### 3.2.5 Attachment-Level Sensing-Aware LOD Readiness (`cadence.py`, `battle.py`)
Unit-level LOD tier classification (`ACTIVE`, `NEARBY`, `DISTANT`), hysteresis (`lod_hysteresis_ticks = 3`), and armed-observer unit witness promotion (`_lod_witness_promotions`) remain intact. In addition, for any operational attachment $a$ with `current_lod_period > 1` that was **admitted** on interval $k$:

$$
\text{lod\_pending\_ready}_{k+1}(a) = \text{True} \quad \text{if } W_k(a) \neq \emptyset.
$$

Properties:
- Actively tracking attachments on unarmed ISR/EW platforms (e.g., `blue_ea18g`'s `esm_suite` maintaining passive `bearing_only` tracks) remain continuously sampled at full rate while holding live witnesses, preventing $2.5\times\text{–}6\times$ bearing-only covariance divergence.
- Non-detecting attachments on the same platform (e.g., `blue_ea18g`'s forward-blind `apg68_radar`) and all non-detecting `NEARBY`/`DISTANT` attachments remain deferred at their LOD periods (`5` / `20`) and execute period-5 / period-20 recovery scans (preserving ~79.5% attachment deferral on `benchmark_battalion`).
- Zero ground-truth leakage: depends exclusively on attachment $a$'s own committed detection witnesses $W_k(a)$.

---

## 4. Checkpoint, Receipt, and Determinism Invariants

1. **Checkpoint Compatibility**:
   - `_CHECKPOINT_VERSION` remains **`119`**.
   - `CADENCE_SCHEMA_VERSION` remains unchanged; `stage_observation_readiness()` mutates only the existing boolean fields `native_pending_ready` and `lod_pending_ready` inside the staged `TacticalCadencePlan` prior to `prepare_interval_commit()`, leaving all `native_next_due`, `lod_next_due`, phase-assignment, deferral-counter, and recovery-witness invariants intact.
   - `PERFORMANCE_RECEIPT_SCHEMA_VERSION` remains **`2`**.
   - `FogOfWarManager.stage_state()` enforces the new tentative-track age invariant (`age_s <= config.coast_timeout_s` for ordinary `TENTATIVE` contacts) fail-closed on checkpoint load.
2. **Determinism & RNG Discipline**:
   - All decisions in `stage_observation_readiness()` iterate in canonical attachment sort order (`TacticalAttachmentIdentity.sort_key()`), consume zero RNG, and never inspect wall-clock time or object memory addresses.
   - Indexed Philox detection/identification blocks remain strictly keyed by `FOWDecisionIdentity` and verified against the raw counter/lane transcript.
   - Fresh-run, deterministic-repeat, fresh-checkpoint continuation, and in-place checkpoint continuation must remain bit-for-bit identical for every flag.

---

## 5. Frozen Fresh-Seed Paired Acceptance Plan (`phase141-performance-semantics-v1`)

The acceptance plan is frozen **before** any fresh acceptance seed is executed:

- **Plan identity**: `phase141-performance-semantics-v1`
- **Fresh held-out seeds (16)**: `14100, 14101, 14102, 14103, 14104, 14105, 14106, 14107, 14108, 14109, 14110, 14111, 14112, 14113, 14114, 14115`.
  - Verified disjoint from all **68** burned v3–v7 seeds (`16` v7 held-out seeds + `52` `excluded_diagnostic_seeds` in `evidence/full:data/validation/performance_semantics/phase118.yaml`).
- **Frozen budgets**: **Identical to Phase 118 v7** (`phase118.yaml` `budgets.common`, `budgets.scan_scheduling`, `budgets.lod` — zero widening, zero deleted pairs, zero modified scenario/catalog/combat inputs).
- **Source & case matrix** (exact Phase 118 v7 source/case matrix, strictly strengthened with native period-2 recovery work proof and in-place checkpoint continuation):
  1. `enable_detection_culling` on `calibration_air_ground` (`max_ticks=1441`, `natural_only`): exact parity + branch receipts + deterministic repeat + fresh & in-place checkpoint continuation.
  2. `enable_soa` on `calibration_air_ground` (`max_ticks=1441`, `natural_only`): exact parity + branch receipts + deterministic repeat + fresh & in-place checkpoint continuation.
  3. `enable_parallel_detection` on `calibration_air_ground` (`max_ticks=1441`, `natural_only`): exact parity + branch receipts + deterministic repeat + fresh & in-place checkpoint continuation.
  4. `enable_scan_scheduling` on `calibration_air_ground` (`max_ticks=1441`, `natural_only`): all v7 `common` + `scan_scheduling` budgets + positive `deferred_native` and later recovery admissions + deterministic repeat + fresh & in-place checkpoint continuation.
  5. `enable_lod` on `calibration_air_ground` (`max_ticks=1441`, `natural_only`): all v7 `common` + `lod` budgets + positive `distant_attachments_deferred` + deterministic repeat + fresh & in-place checkpoint continuation.
  6. `enable_lod` on `suwalki_gap` (`max_ticks=121`, `cutoff_tick=120`, `natural_or_cutoff`): all v7 `common` + `lod` budgets + positive `nearby_attachments_deferred` on every pair + complete-case LOD `period=5` recovery work proof (`recovery_admissions`, `recovery_admissions_with_indexed_work`, `indexed_detection_blocks` > 0) + deterministic repeat + fresh & in-place checkpoint continuation.
- **Raw evidence storage**: Full JSON shards, manifest, and `SHA256SUMS` stored under gitignored `artifacts/evidence/phase-141/` with independent strict reload verification; exact SHA-256 digests and manifest recorded in `docs/devlog/phase-141.md` for coordinator archiving onto `evidence/full`.

### 5.1 Honest Unified Re-Enablement Policy
- Each governed flag (`enable_scan_scheduling`, `enable_lod`) is promoted to `PerformanceFlagSupportDisposition.SUPPORTED_MODEL_APPROXIMATION_VALIDATED` across **all** unified boundaries (scenario YAML, API `/api/runs`, `/api/analysis`, `/api/meta/performance-flags`, `SimulationRuntimeFactory`, `CalibrationSchema`, `SimulationEngine`, `ContextCheckpoint`, `BattleManager`) **only if** its redesigned model achieves a clean independent reload-verified `PASS` across every pair and branch check in `phase141-performance-semantics-v1`.
- Non-default LOD tuning intervals (`lod_nearby_interval != 5`, `lod_distant_interval != 20`, `lod_hysteresis_ticks != 3`) remain guarded by `LOD_RUNTIME_COMPATIBILITY_DEFAULTS` because only the canonical `(5, 20, 3)` parameterization is validated by `phase141-performance-semantics-v1`.
- Prior Phase 118 v7 negative evidence (`retained_v7_verdict=FAIL`, `phase118-performance-semantics-v7`, manifest SHA-256 `bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`) is preserved immutably in `PERFORMANCE_FLAG_REGISTRY` and exposed alongside the active Phase 141 evidence on `GET /api/meta/performance-flags`.
- If either flag fails any fresh acceptance pair or branch check without budget widening, it honestly retains `unsupported_failed_semantic_validation`.

---

## 6. Design Review (`$design-review`)

Pre-implementation design review against current architecture (`fb8f538`), sourced military/mathematical foundations, production wiring, and observability:

1. **Architecture & Ownership**:
   - `TacticalCadenceScheduler` (`cadence.py`) remains the single authoritative owner of attachment cadence state and transactional staging (`stage_observation_readiness` mirrors `stage_witness_promotions` atomically before `prepare_interval_commit`).
   - `StateEstimator` (`estimation.py`) owns Kalman gating and track lifecycle (`manage_tracks` tentative aging + confirmed-track maneuver gate); `FogOfWarManager` (`fog_of_war.py`) mirrors the tentative age invariant during checkpoint staging.
   - `BattleManager` (`battle.py`) orchestrates FOW observation staging and enforces `min_range_m` symmetrically on `FOW_OBSERVER_TRACK_SUPPORT`.
   - Zero edits to `_execute_morale`, guerrilla concealment hooks, combat/catalog/scenario YAML data, or shared documentation registries.
2. **Sourced Foundations & Physical Consistency**:
   - Every change maps directly to a Tier 1 radar/tracking citation (Blackman & Popoli 1999; Bar-Shalom et al. 2001, 2011; Skolnik 2008).
   - Zero ground-truth leakage into scheduling or LOD readiness; zero hidden covariance floors or budget relaxations; `REM-044` `TrackCovarianceProvenance` preserved verbatim.
3. **Observability & Fail-Closed Guarantees**:
   - All existing `PerformanceExecutionReceipt` accounting invariants remain closed (`admitted`, `deferred`, `native_recoveries_by_period`, `lod_recoveries_by_period`).
   - Burned-seed diagnostic verification (52/52 PASS on `calibration_air_ground` scan scheduling with `max_cov=0.1734`, `max_ev=0.0000`, `max_tt=0.0497`; 20/20 PASS on `suwalki_gap` LOD with `cov=0.0000` on 19/20 and `0.2446` on 1/20; ~79.5% attachment deferral preserved on `benchmark_battalion`).
4. **Verdict**: **APPROVED FOR IMPLEMENTATION** (contingent on passing the independent reload-verified fresh-seed acceptance study `phase141-performance-semantics-v1` before flipping production support dispositions).

---

## 7. Independent Reload-Verified Acceptance Outcome

The frozen study `phase141-performance-semantics-v1` (`plan_sha256=3a2fe551042eb7d155546edd1760d1cdbb747e14c9dd0f416d8b780f6c6e2a75`) was published in strict schema-2 format (stripping inline attempt observations into deduplicated compressed `observation_objects`; total 5-shard size `67,566,892` bytes / `64.44 MiB`, largest shard `37,537,485` bytes / `35.80 MiB`) and independently reloaded through `load_manifest_with_shared_provenance()` with zero validation errors:

- **Internal manifest `artifact_sha256`**: `059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434`
- **Raw manifest file SHA-256**: `292523a94c6c6044e45b3f8fe08718ca96335709a52b151bdfa039615e4f7ded`
- **Shared provenance SHA-256**: `ecd97962309cc77aba525166d23329f523528ff258b1f100d357881f3636cd86`
- **Runtime manifest handoff (`runtime-manifest-handoff.json`)**: `handoff_sha256=c7d06375791ff423c0acfacfc5beec0bfbb1f56ca125c71a851f784ec69b3930` (cryptographically links execution `RuntimeAffectingManifest` `b31cd4031a1f9cc94d53c36d5a7ac3e1bb857b3e4b981b0a28f1ec9eb2d9e87f` to final tree `2fd8272e565134ea8b9542b22b28f0eb4e9d1231fdb9d845f1ed1e1c9665ff5b` across exactly two post-execution files: `stochastic_warfare/simulation/battle.py` bit-exact pair-indexing and `stochastic_warfare/simulation/performance_flags.py` manifest binding).

### 7.1 Honest Split Disposition Under Unmodified Schema-2 Rules

1. **Validated & Promoted (`PASS`)**:
   - `enable_detection_culling` (`16/16` pairs exact `PASS`, `artifact_sha256=ce00ad64...`)
   - `enable_scan_scheduling` (`16/16` fresh pairs `PASS`, `16/16` `semantic_delta_observed=True`, `artifact_sha256=fc54eba1...`; additionally replicated `16/16 PASS` with `16/16` `semantic_delta_observed=True` on independent fresh diagnostic seeds `14200..14215`, totaling `84/84 PASS` across all diagnostic and held-out seeds)
   - `enable_soa` (`16/16` pairs exact `PASS`, `artifact_sha256=0da8bb50...`)
   - `enable_parallel_detection` (`16/16` pairs exact `PASS`, `artifact_sha256=40fbdbc4...`)
2. **Honestly Retained Unsupported (`FAIL` — Clean Follow-Up Split)**:
   - `enable_lod` (`artifact_sha256=e083f4c7...`) passed all `32/32` pair-level budget checks and produced `55` `suwalki_gap` period-5 recovery admissions (`7` with indexed RNG work, `35` indexed detection blocks) on `14100..14115`, but honestly failed the unmodified schema-2 case-level gate `validate_shard_against_plan()` with `case:enable_lod|calibration_air_ground:no_nonzero_semantic_delta`: post-`REM-047a`, `calibration_air_ground` terminates in `37–41` ticks while the only non-`ACTIVE` units are 8 `DISTANT` `red_t72m` tanks whose sole `800 m` `active_ir_sight` cannot detect any Blue unit (`0/16` held-out and `0/24` diagnostic pairs produced a nonzero semantic delta).
   - Furthermore, an independent diagnostic fresh-seed replication (`14200..14215`) on `suwalki_gap` produced `0/16` seeds with `recovery_admissions_with_indexed_work > 0` because keeping actively tracking `esm_suite` full-rate leaves only blind forward-facing `apg68_radar` deferred in `NEARBY`, whereas deferring bearing-only `esm_suite` at `period=5` inflates posterior covariance by `3.5–4x` (`rel_cov=0.83–5.99 >> 0.50` frozen budget).

Accordingly, under the Honest Unified Re-Enablement Policy (§5.1):
- `enable_scan_scheduling` is promoted to `PerformanceFlagSupportDisposition.SUPPORTED_MODEL_APPROXIMATION_VALIDATED` (`retained_shard_status=PASS`, `retained_v7_verdict=FAIL`) across all unified boundaries.
- `enable_lod` honestly retains `PerformanceFlagSupportDisposition.UNSUPPORTED_FAILED_SEMANTIC_VALIDATION` (`retained_shard_status=FAIL`, `retained_v7_verdict=FAIL`) across all unified boundaries (with `LOD_RUNTIME_COMPATIBILITY_DEFAULTS` (`5, 20, 3`) also kept fail-closed) and is cleanly split for a follow-up phase.
- The immutable Phase 118 v7 negative record (`retained_v7_verdict=FAIL`, `bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`) is preserved in `PERFORMANCE_FLAG_REGISTRY` and exposed alongside active Phase 141 evidence (`059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434`) on `GET /api/meta/performance-flags`. Full artifact SHA-256 digests and per-case metrics are recorded in [phase-141.md](../devlog/phase-141.md).
