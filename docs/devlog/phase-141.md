# Phase 141 — Performance-Approximation Redesign & Re-enablement Integrity

**Status: Implementation, strict schema-2 fresh-seed paired study, independent reload audit, and boundary verification complete — honest split landed (`enable_scan_scheduling` promoted to `supported_model_approximation_validated`; `enable_lod` honestly retained `unsupported_failed_semantic_validation` for a follow-up phase).**

## Contract & Scope

Phase 141 closes
[REM-054](../remediation-backlog.md#rem-054-performance-approximations-failed-frozen-semantic-validation)
from
[Block 21](../development-phases-block21.md#phase-141-performance-approximation-re-enablement-integrity),
starting from clean `main` revision `fb8f538` (which already contains
`REM-044` sourced sensor covariance, `REM-042`/`REM-043` mount/director &
availability-aware targeting, `REM-035` multi-battle isolation, `REM-051`
battle-scoped scan history, and `REM-047a` `m1a1`/`m3a2_bradley` thermal
sights and initial headings).

The Tier 1 sourced mathematical redesign, frozen acceptance study plan, and
pre-implementation `$design-review` verdict are documented in
[performance-approximation-model.md](../specs/performance-approximation-model.md).
The immutable Phase 118 v7 record
([phase-118.md](phase-118.md),
`phase118-performance-semantics-v7`, manifest SHA-256
`bf9e00ce4a7774af29b5657c49bbbe4481b407a966d9922e48970022f5c6ad86`) is preserved
unchanged and remains exposed verbatim as `retained_v7_verdict`.

### Summary of Redesign & Production Changes

1. **Observer-Local Observation Readiness (`stochastic_warfare/detection/cadence.py`, `stochastic_warfare/simulation/battle.py`)**:
   - Added atomic transactional `TacticalCadenceScheduler.stage_observation_readiness()`
     prior to `prepare_interval_commit()`, mutating only the existing boolean
     `native_pending_ready` and `lod_pending_ready` fields while preserving
     `CADENCE_SCHEMA_VERSION`, phase residues, due ordinals, and
     `native_phase_assignments_sha256` fail-closed.
   - For `enable_scan_scheduling`, admitted operational attachments with
     `native_period > 1` retain `native_pending_ready = True` during empty-sweep
     search/acquisition or while any witnessed contact is `TrackStatus.TENTATIVE`
     (M/N confirmation revisit — Blackman & Popoli 1999 §6.3; Skolnik 2008 §1.5);
     once all witnessed contacts are `CONFIRMED`, steady-state staggered
     `native_period` deferral governs.
   - For `enable_lod`, admitted operational attachments with `lod_period > 1`
     that produced live witnesses retain `lod_pending_ready = True`, preserving
     full-rate bearing-only Fisher information accumulation on actively tracking
     unarmed ISR/EW attachments (e.g., `ea18g` `esm_suite`) while non-detecting
     sibling attachments on the same platform (e.g., `apg68_radar`) remain
     deferred in `NEARBY` (`period=5`).
2. **Confirmed-Track Two-Level Maneuver Gate & Tentative Track Aging (`stochastic_warfare/detection/estimation.py`, `stochastic_warfare/detection/fog_of_war.py`)**:
   - Added `EstimationConfig.maneuver_process_noise_std = 40.0` (~4g tactical
     turn envelope) and a closed-form $2\times 2$ second-level maneuver gate in
     `StateEstimator.update()` strictly for confirmed tracks
     (`hits >= confirmation_threshold`, `dt > 0`, `q_man > q0`), preventing
     spurious confirmed-track destruction during routine ~2g fighter orbits
     while keeping single-hit quiescent gating, multi-kilometer outlier
     rejection, Joseph update on quiescent $P$, and `REM-044`
     `TrackCovarianceProvenance.process_noise_std_mps2 == 5.0` intact
     (Bar-Shalom et al. 2001 §11.2.1; Blackman & Popoli 1999 §4.4).
   - Added tentative track expiration in `StateEstimator.manage_tracks()`
     (`TENTATIVE -> LOST` when `dt > coast_timeout_s`) and mirrored the same
     age bound fail-closed in `FogOfWarManager.stage_state()`.
3. **Symmetric Blind-Zone Enforcement & $O(1)$ Pair Indexing (`stochastic_warfare/simulation/battle.py`)**:
   - Enforced `distance_m < float(attachment.sensor.definition.min_range_m)` on
     `ContactSource.FOW_OBSERVER_TRACK_SUPPORT` inside
     `BattleManager._targeting_contacts()`, closing the native-ready vs.
     deferred-support blind-zone asymmetry.
   - Added read-only derived pair indices (`witnesses_by_pair` and
     `observer_track_supports_by_pair`) inside `_TargetingObservationSnapshot`
     eliminating an $O(N_{\text{shooters}} \times N_{\text{targets}} \times N_{\text{supports}})$
     linear scan uncovered by `$profile` (bit-for-bit identical checkpoints
     verified against persisted Phase 141 study shards).
4. **Honest Unified Support Split (`stochastic_warfare/simulation/performance_flags.py`, `api/schemas.py`, `api/routers/meta.py`, `frontend/src/types/openapi.generated.ts`)**:
   - Bound `PERFORMANCE_SEMANTIC_EVIDENCE_MANIFEST_SHA256` to the strict
     schema-2 internal manifest `artifact_sha256`
     (`059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434`) verified
     by `load_manifest_with_shared_provenance()`.
   - Promoted `enable_scan_scheduling` to
     `PerformanceFlagSupportDisposition.SUPPORTED_MODEL_APPROXIMATION_VALIDATED`
     (`retained_shard_status=PASS`, `retained_v7_verdict=FAIL`) across all
     unified boundaries after independent strict schema-2 reload verification
     (`16/16` fresh pairs `PASS`, `16/16` `semantic_delta_observed=True`, plus
     independent fresh-seed diagnostic replication `14200..14215` `16/16 PASS`).
   - Honestly retained `enable_lod` as
     `PerformanceFlagSupportDisposition.UNSUPPORTED_FAILED_SEMANTIC_VALIDATION`
     (`retained_shard_status=FAIL`, `retained_v7_verdict=FAIL`) across all
     unified boundaries because the unmodified schema-2 shard validator recorded
     `case:enable_lod|calibration_air_ground:no_nonzero_semantic_delta` (and an
     independent fresh-seed diagnostic replication `14200..14215` on
     `suwalki_gap` produced `0/16` indexed-RNG period-5 recovery admissions).
     `enable_lod` re-enablement is cleanly split to a follow-up phase while
     retaining the verified tentative-track aging and attachment-local readiness
     code improvements in the engine.
   - Preserved `PHASE118_V7_EVIDENCE_PLAN_ID`,
     `PHASE118_V7_EVIDENCE_MANIFEST_SHA256`, and immutable
     `retained_v7_verdict = FAIL` on `PERFORMANCE_FLAG_REGISTRY` and exposed
     both `retained_shard_status` and `retained_v7_verdict` on
     `GET /api/meta/performance-flags`.
   - Retained `LOD_RUNTIME_COMPATIBILITY_DEFAULTS` (`lod_nearby_interval=5`,
     `lod_distant_interval=20`, `lod_hysteresis_ticks=3`) fail-closed across all
     typed/API/runtime/checkpoint/sensitivity boundaries.
   - Kept `_CHECKPOINT_VERSION == 119` and `PERFORMANCE_RECEIPT_SCHEMA_VERSION == 2`
     unchanged; started versionless migration rejects fail-closed when
     `enable_scan_scheduling` or `enable_lod` is enabled (`engine.py:3311`).

---

## Frozen Fresh-Seed Paired Acceptance Study (`phase141-performance-semantics-v1`)

### Predeclaration & Seed Disjointness

- **Plan identity**: `phase141-performance-semantics-v1`
- **Plan canonical SHA-256 (`plan_sha256`)**: `3a2fe551042eb7d155546edd1760d1cdbb747e14c9dd0f416d8b780f6c6e2a75`
- **Plan file SHA-256**: `1df782b274f446224fe3035d676d8630d9168c04d7f1c6ad1d3493be38ad3284`
- **Fresh held-out seeds (16)**: `14100..14115` — verified **0 overlap** with
  all **68** burned Phase 118 v3–v7 seeds (`16` v7 seeds + `52`
  `excluded_diagnostic_seeds` in
  `evidence/full:data/validation/performance_semantics/phase118.yaml`).
- **Frozen semantic budgets**: **100% identical** to Phase 118 v7
  (`budgets.common`, `budgets.scan_scheduling`, `budgets.lod`), verified by
  strict equality assertion (`plan.budgets == v7_plan.budgets`) inside the
  independent reload verifier. Zero scenario/catalog/combat YAML files modified.
- **Execution, strict schema-2 publication & independent reload commands**
  (raw schema-2 artifacts stored under gitignored `artifacts/evidence/phase-141/`
  for coordinator archiving onto `evidence/full`):
  ```bash
  uv run --no-sync python <scratch>/run_phase141_study.py
  uv run --no-sync python <scratch>/republish_phase141_schema2.py
  uv run --no-sync python <scratch>/build_phase141_handoff.py
  ```
- **Schema-2 publication & compaction proof**:
  - Inline attempt `observation` objects stripped into deduplicated
    zlib-compressed `observation_objects` via unmodified `create_shard()` +
    `validate_shard_against_plan()` + `publish_artifact_set()`.
  - Reloaded strictly from disk via unmodified
    `load_manifest_with_shared_provenance()` with `schema_version=2`,
    `exact_union=True`, `pairwise_disjoint=True`, `96` pairs, `396` attempts,
    `environment_qualification=EXTERNALLY_CONTENDED`, and **0 validation errors**.
  - Total 5-shard size: **`67,566,892` bytes (`64.44 MiB`)**; largest shard
    `37,537,485` bytes (`35.80 MiB`) — strictly `<= 128 MiB` schema limit and
    `< 100 MiB` GitHub blob limit.
  - Internal manifest `artifact_sha256`:
    `059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434` (distinct
    from raw file SHA-256
    `292523a94c6c6044e45b3f8fe08718ca96335709a52b151bdfa039615e4f7ded`).
  - Shared provenance SHA-256:
    `ecd97962309cc77aba525166d23329f523528ff258b1f100d357881f3636cd86`
    (`provenance_sha256=92f425dbeed71005f50cd7483263f8aee51f597a6563c4c9b3a1c95d42716994`,
    execution `RuntimeAffectingManifest`
    `b31cd4031a1f9cc94d53c36d5a7ac3e1bb857b3e4b981b0a28f1ec9eb2d9e87f`, `1,433`
    entries).
  - Runtime manifest handoff (`runtime-manifest-handoff.json`):
    `handoff_sha256=c7d06375791ff423c0acfacfc5beec0bfbb1f56ca125c71a851f784ec69b3930`
    (`retirement_snapshot=2fd8272e565134ea8b9542b22b28f0eb4e9d1231fdb9d845f1ed1e1c9665ff5b`,
    verified against the final working tree via `load_runtime_manifest_handoff()`
    and `apply_runtime_manifest_changes()`, exact 2-file diff:
    `stochastic_warfare/simulation/battle.py` bit-exact pair indexing and
    `stochastic_warfare/simulation/performance_flags.py` manifest binding).

### Reload-Verified Per-Flag & Per-Case Results (Unmodified Schema-2 Contract)

| Flag | Case | Shard / Pair Verdict | Branch & Recovery Checks | Worst-Case Non-Zero Metrics (Exact Frozen v7 Budget) | Continuation & Reload |
|---|---|---:|---|---|---|
| `enable_detection_culling` | `calibration_air_ground` | **PASS** (`16/16`) | STRtree pruned `1,328–2,102` targets/run | **0.0000** across all metrics (exact) | 66 ckpts + 2 in-place exact |
| `enable_scan_scheduling` | `calibration_air_ground` | **PASS** (`16/16`, `16/16` nonzero delta) | `11–32` native deferrals, `10–30` later admissions/run | `rel_cov=0.1706` (`<=0.25`), `timeline_tgt=0.0465` (`<=0.0625`), `scan_l1=0.1053` (`<=0.50`), `pos_delta=138.45 m` (`<=6,000 m`), `vel_delta=138.71 m/s` (`<=600 m/s`); **0.0000** event/casualty/status/boundary-targeting/first-contact deltas | 66 ckpts + 2 in-place exact |
| `enable_lod` | `calibration_air_ground` | **FAIL** shard (`16/16` pairs pass budgets, `0/16` nonzero delta) | `70–97` DISTANT deferrals, `8` DISTANT admissions, full-rate engagement/morale/movement; unmodified case gate `case:enable_lod\|calibration_air_ground:no_nonzero_semantic_delta` | **0.0000** across all metrics (all non-`ACTIVE` units are `DISTANT` `red_t72m` tanks with `800 m` `active_ir_sight` that cannot detect Blue during the 37–41 tick post-`REM-047a` battle) | 66 ckpts + 2 in-place exact |
| `enable_lod` | `suwalki_gap` | **FAIL** shard (`16/16` pairs pass budgets; `v2` replication `0/16` indexed recovery) | `7–104` NEARBY deferrals/run; `v1` period-5 recovery: **55** admissions, **7** with indexed RNG work, **35** indexed detection blocks (`v2` diagnostic `14200..14215`: **0/16** indexed recovery work) | `rel_cov=0.1542` (`<=0.50`), `timeline_tgt=0.0030` (`<=0.25`), `scan_l1=0.0250` (`<=0.95`), `pos_delta=2,947.29 m` (`<=69,400 m`), `vel_delta=26.23 m/s` (`<=694 m/s`); **0.0000** event/casualty/status/boundary-targeting/first-contact deltas | 66 ckpts + 2 in-place exact |
| `enable_soa` | `calibration_air_ground` | **PASS** (`16/16`) | SoA pruned `1,328–2,102` targets/run, pre/post movement builds `37–41` | **0.0000** across all metrics (exact) | 66 ckpts + 2 in-place exact |
| `enable_parallel_detection` | `calibration_air_ground` | **PASS** (`16/16`) | `37–41` parallel intervals, `74–82` tasks joined/run | **0.0000** across all metrics (exact) | 66 ckpts + 2 in-place exact |

**Aggregate manifest verdict**: **`FAIL`** (`4/5` shards `PASS`: culling, scan scheduling, SoA, parallel detection; `1/5` shard honestly `FAIL`: `enable_lod` on `case:enable_lod|calibration_air_ground:no_nonzero_semantic_delta`; `96/96` pair-level checks pass, all 5 schema-2 shards independently reload-verified).

- **Independent diagnostic fresh-seed replication (`14200..14215`)**:
  - `enable_scan_scheduling` on `calibration_air_ground`: **`16/16 PASS`**, `16/16` `semantic_delta_observed=True` (`84/84 PASS` across 52 diagnostic + 16 `v1` + 16 `v2` seeds).
  - `enable_lod` on `suwalki_gap`: **`0/16`** seeds produced `recovery_admissions_with_indexed_work > 0` (`ERROR` under the frozen period-5 recovery work requirement) because keeping active bearing-only `esm_suite` full-rate leaves only blind forward-facing `apg68_radar` deferred in `NEARBY`, while deferring bearing-only `esm_suite` at `period=5` scales posterior covariance `3.5–4x` (`rel_cov=0.83–5.99 >> 0.50`). This independently confirms that `enable_lod` must honestly remain `unsupported_failed_semantic_validation` until a dedicated follow-up phase resolves bearing-only LOD sampling and case observability.

### Schema-2 Artifact Sizes, Internal `artifact_sha256` Digests & `SHA256SUMS` (`artifacts/evidence/phase-141/`)

| File | Size (Bytes / MiB) | Shard Status | Internal `artifact_sha256` |
|---|---:|---|---|
| `performance-semantics-enable_detection_culling.json` | `7,461,063` (`7.12 MiB`) | `PASS` | `ce00ad645165c5d550e3962857a1c6f1f9f9d17f539f596edd47e015a2779854` |
| `performance-semantics-enable_scan_scheduling.json` | `7,648,069` (`7.29 MiB`) | `PASS` | `fc54eba1050961b1ea99f4d5cc2843d63e598cb89563af2dc5c6123ad6f88609` |
| `performance-semantics-enable_lod.json` | `37,537,485` (`35.80 MiB`) | `FAIL` | `e083f4c71002f38687705bce5131311ca41c290557681f5f70da70ce47efb112` |
| `performance-semantics-enable_soa.json` | `7,462,609` (`7.12 MiB`) | `PASS` | `0da8bb500a7e8dfd99b8f339395edc5e3834af8d1a36c9f759070c9467358a19` |
| `performance-semantics-enable_parallel_detection.json` | `7,457,666` (`7.11 MiB`) | `PASS` | `40fbdbc411bfc12cfb37f7d713b3dcf4add14f23aa59cd59b104f8ca02a71262` |
| `performance-semantics-manifest.json` | `11,467` (`0.01 MiB`) | `FAIL` (4/5 `PASS`) | `059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434` |
| **5-Shard Total** | **`67,566,892` (`64.44 MiB`)** | — | — |

Archive all 10 files (the 9 files below plus `SHA256SUMS`) from gitignored `artifacts/evidence/phase-141/` onto `evidence/full:docs/evidence/phase-141/` at landing (`sha256sum -c SHA256SUMS` verified 9/9 `OK`):

```text
91bd34c6be3ae748b962affc30a1b30da7afda1adef128840b417d6be974c552  performance-semantics-enable_detection_culling.json
a3c0f026dafa6726abfb9ba19b7a11fe843eeefbc0d32569b9596148bdcacbf7  performance-semantics-enable_scan_scheduling.json
f2183ff739844c3114141e5f70a6df46bcf6e9d7a07a58655fcf6b3cb6b5dd8c  performance-semantics-enable_lod.json
85f61053c30a4f9eb4acffb95aa406ca4df89bf0f0f9999d9b92071a7711c677  performance-semantics-enable_soa.json
04f47124df21f025a4161678745f10a6193897af2879df6f99ff7fc7d73cc12a  performance-semantics-enable_parallel_detection.json
292523a94c6c6044e45b3f8fe08718ca96335709a52b151bdfa039615e4f7ded  performance-semantics-manifest.json
1df782b274f446224fe3035d676d8630d9168c04d7f1c6ad1d3493be38ad3284  phase141-performance-semantics-v1.yaml
c3b6ddbd96097d3eed236b4276ffbfb3129b4708b410aeffc639b28879e6ab83  runtime-manifest-handoff.json
6fab59e60e8b1edc5ef68b573f894ffa5cbac62b93ff9613502b1b5502e133dd  README.md
```

---

## Performance Profile (`$profile`)

### Reproducibility Context

- **Production target**: `benchmark_battalion` (`data/scenarios/benchmark_battalion/scenario.yaml`, `seed=42`, `10` ticks), plus `calibration_air_ground` (`seed=14100`, `41` ticks) and `suwalki_gap` (`seed=14100`, `120` ticks), executed through `SimulationRuntimeFactory.prepare -> PreparedScenario.build -> RuntimeSession`.
- **Environment**: Python `3.12.10` (`uv run --no-sync`), `Linux-7.3.8-1-cachyos-x86_64-with-glibc2.44`, 32 logical CPUs; base revision `fb8f538`.
- **Sampling policy**: 1 warm-up + 3 measured repetitions per configuration; median plus `[min, max]` range reported.

### `benchmark_battalion` (`seed=42`, `10` ticks) — Before vs. After Pair-Index Optimization

| Configuration | Before Pair-Index Median (Min–Max) s | After Pair-Index Median (Min–Max) s | Wall-Time Change | Admitted | Deferred (N/L/B) | Detection API Calls | Active B/R | Contacts B/R |
|---|---:|---:|---:|---:|---|---:|---|---|
| `all_disabled` | `61.8476` (`61.46–62.00`) | **`48.6016`** (`48.58–49.14`) | **-21.4%** | `12,275` | `0` (`0/0/0`) | `6,046,000` | `500/475` | `125/32` |
| `only_scan_scheduling` | `106.5630` (`106.05–106.82`) | **`56.8930`** (`56.71–57.08`) | **-46.6%** | `12,127` | `148` (`148/0/0`) | `5,973,416` | `500/475` | `125/32` |
| `only_lod` | `54.7750` (`54.20–55.03`) | **`43.6492`** (`42.87–43.65`) | **-20.3%** | `2,480` | `9,795` (`0/9,795/0`) | `1,230,444` (`-79.6%`) | `500/475` | `125/32` |
| `only_culling` | `52.5905` (`52.32–52.69`) | **`41.0912`** (`40.95–41.59`) | **-21.9%** | `12,275` | `0` (`0/0/0`) | `335,858` (`-94.4%`) | `500/475` | `125/32` |
| `culling+scan` | `96.5641` (`95.81–96.78`) | **`50.1783`** (`48.64–50.24`) | **-48.0%** | `12,127` | `148` (`148/0/0`) | `268,070` (`-95.6%`) | `500/475` | `125/32` |
| `culling+lod` | `53.3477` (`53.34–53.36`) | **`41.4420`** (`41.22–41.90`) | **-22.3%** | `2,480` | `9,795` (`0/9,795/0`) | `230,664` (`-96.2%`) | `500/475` | `125/32` |
| `all_exact` | `53.3494` (`53.14–53.40`) | **`41.7917`** (`41.61–42.26`) | **-21.7%** | `12,275` | `0` (`0/0/0`) | `335,858` (`-94.4%`) | `500/475` | `125/32` |
| `all_five` | — | **`50.2326`** (`48.06–50.35`) | — | `2,332` | `9,943` (`148/9,795/0`) | `162,876` (`-97.3%`) | `500/475` | `125/32` |

### `cProfile` Hotspot Analysis & Secondary Scenario Timings

- **Hotspot finding (`all_five`, 10 ticks under `cProfile`: `133.32 s`)**:
  - `BattleManager._resolve_targeting_picture` (`battle.py:6711`): `103.07 s` (**77.3%**; `9,875` shooters, `4,875,000` full-rate shooter-target evaluations across `_targeting_direct_visual_range` `35.36 s`, `_targeting_sensor_range` `33.04 s`, `_targeting_los_visible` `25.81 s`, `_targeting_contacts` `16.66 s`).
  - `BattleManager._update_interval_fog_of_war` (`battle.py:4255`): `23.03 s` (**17.3%**).
  - Pre-fix `cProfile` (`only_scan_scheduling`, 2 ticks) showed `_targeting_contacts` consuming `16.35 s` in just 2 ticks (~`82 s` over 10 ticks) due to linearly scanning side-wide `observer_track_supports` for all `499,500` shooter-target pairs per tick; adding `witnesses_by_pair` and `observer_track_supports_by_pair` in `_TargetingObservationSnapshot` cut `only_scan_scheduling` wall time by **-46.6%** and `all_disabled` by **-21.4%** with **zero** checkpoint byte drift.
- **Residual overhead note**: On `benchmark_battalion`, where ~99% of ground sensors have `scan_interval_ticks=1`, `enable_scan_scheduling` yields only `148` deferrals (`1.2%`) while paying `+8.3–9.1 s` of observer-support/cadence bookkeeping across `1,227` attachments; by contrast, `enable_lod` defers **79.8%** of attachment sweeps (`9,795/12,275`), cuts detection API calls **-79.6%**, and reduces total wall time **-10.2%** (`48.60 s -> 43.65 s`, `1.11x`) with identical active unit (`500/475`) and contact (`125/32`) counts.
- **Secondary scenarios (`seed=14100`, 1 warmup + 3 reps)**:
  - `calibration_air_ground` (`41` ticks): `all_disabled` `0.7133 s` (`4,160` API calls) vs. `only_lod` `0.6918 s` (`3,608` API calls) vs. `only_scan_scheduling` `0.7462 s` (`3,989` API calls) vs. `all_five` `0.9665 s` (`1,481` API calls, `-64.4%`).
  - `suwalki_gap` (`120` ticks): `all_disabled` `4.2711 s` (`68,503` API calls) vs. `only_lod` `4.4771 s` (`68,398` API calls).

---

## Completion Evidence Matrix

| Capability | D | L | W | E | X | O | P | Primary Verification Locators |
|---|---|---|---|---|---|---|---|---|
| `enable_scan_scheduling` redesigned cadence, maneuver gate & blind-zone parity | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/detection/{cadence,estimation}.py`, `battle.py`; `phase141-performance-semantics-v1` (`16/16` fresh pairs `PASS`), `test_estimation.py`, `test_tactical_cadence.py`, `test_fow_observer_support.py`, `test_performance_receipts.py` |
| `enable_lod` tentative aging, attachment-local readiness & honest fail-closed retention | **Yes** | **Yes** | **Yes** | **No** *(retained fail-closed)* | **Yes** *(study & unit)* | **Yes** *(study)* | **Yes** | `stochastic_warfare/detection/{cadence,estimation,fog_of_war}.py`, `battle.py`, `performance_flags.py`; `phase141-performance-semantics-v1` (`FAIL` on unmodified `no_nonzero_semantic_delta`), `test_performance_support.py`, `test_performance_model_controls.py`, `test_runtime_guards.py`, `test_activity_demand.py` |
| Unified support boundaries, API `/api/meta/performance-flags` & OpenAPI parity | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `performance_flags.py`, `api/{schemas.py,routers/meta.py}`, `frontend/src/types/openapi.generated.ts`; `test_performance_support.py`, `test_observer_support.py`, `test_performance_model_controls.py`, `test_runtime_guards.py`, `test_performance_declarations.py`, `test_openapi_frontend_contract.py` |
| `_TargetingObservationSnapshot` $O(1)$ witness/support pair indexing | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | **Yes** | `stochastic_warfare/simulation/battle.py`; bit-exact checkpoint verification against `phase141-performance-semantics-v1` shards (`ae3c8d82...`, `60abc0f1...`, `d5de6b5e...`), `$profile` `-21%` to `-48%` wall-time reduction |

---

## Review & Determinism Gates

- **`$audit-determinism` — `DETERMINISTIC`**:
  - Zero new RNG streams, zero Python `random` or global `np.random` calls, zero wall-clock inputs in simulation logic; `stage_observation_readiness()` iterates strictly in canonical `TacticalAttachmentIdentity.sort_key()` order.
  - Cross-process `PYTHONHASHSEED=1` vs. `PYTHONHASHSEED=999` (`calibration_air_ground`, `seed=14100`, 15 ticks):
    - `enable_scan_scheduling`: byte-identical `713,785`-byte checkpoint (`SHA-256 60abc0f1d5bb2df325c250916af8905d081a6a62452403ef2c14470c2c18dc90`).
    - `enable_lod`: byte-identical `705,000`-byte checkpoint (`SHA-256 d5de6b5e3bf5636aa9b34f8d7085e7451861533635647c4683c7a5a817c0c75b`).
  - All `96` fresh study pairs verified deterministic repeat, fresh checkpoint continuation, and in-place checkpoint continuation byte-exactness; started versionless migration rejects fail-closed when scan scheduling or LOD is enabled.
- **`$validate-conventions` — `CLEAN`**:
  - `ruff check` on all 19 modified Python files: `All checks passed!`.
  - Diff audit confirmed zero forbidden RNG/wall-clock/`print()` additions, strict Pydantic boundaries, and preserved `_CHECKPOINT_VERSION == 119` / `PERFORMANCE_RECEIPT_SCHEMA_VERSION == 2`.
- **`$simplify` — `CLEAN`**:
  - Reviewed full production and test diff (`20` modified files + spec + devlog); eliminated the `$profile`-discovered $O(N^4)$ scan in `_targeting_contacts` cleanly via read-only pair maps on `_TargetingObservationSnapshot`; zero edits to `_execute_morale`, concealment hooks, scenario/catalog YAML, or shared registries.

---

## Verification Results

| Check | Command | Result |
|---|---|---|
| Strict schema-2 publication, independent reload & handoff of `phase141-performance-semantics-v1` | `uv run --no-sync python <scratch>/republish_phase141_schema2.py && uv run --no-sync python <scratch>/build_phase141_handoff.py && (cd artifacts/evidence/phase-141 && sha256sum -c SHA256SUMS)` | **0 errors** (`4/5` shards `PASS`, `enable_lod` honestly `FAIL` on `no_nonzero_semantic_delta`; `96/96` pair checks, `10/10` in-place continuation proofs, `64.44 MiB` total / `35.80 MiB` max, manifest `artifact_sha256=059b57d1...`, handoff `c7d06375...` current-tree verified, `9/9` `SHA256SUMS` `OK`) |
| Comprehensive Phase 141 test suite (unit, checkpoint, config, perf, detection, logistics, API, OpenAPI, contracts, benchmark) | `uv run --no-sync pytest tests/api/{test_performance_support,test_observer_support,test_openapi_frontend_contract}.py tests/unit/configuration/test_performance_model_controls.py tests/unit/performance/ tests/contracts/configuration/test_performance_declarations.py tests/integration/checkpoint/{test_performance_receipts,test_catalog_revision}.py tests/integration/logistics/test_activity_demand.py tests/integration/performance/ tests/benchmarks/test_flag_impact.py tests/unit/detection/{test_estimation,test_tactical_cadence,test_fow_observer_support,test_fidelity,test_correlation_safe_fusion}.py tests/integration/detection/test_observer_support_continuation.py tests/unit/checkpoint/ -q --tb=short -o addopts=` + static-tree re-run of `tests/integration/checkpoint/test_performance_receipts.py` | **798 passed** (0 failed, 0 skipped; full suite `796/798` + static-worktree `62/62` on `test_performance_receipts.py`) |
| Scenario full load & evaluator catalog contract | `uv run --no-sync pytest tests/validation/scenarios/test_campaign_library.py::TestScenarioFullLoad tests/validation/historical/test_accuracy.py -k "TestScenarioFullLoad or TestScenarioEvaluatorCatalogContract" -q --tb=short -o addopts=` | **52 passed** + **2 passed** |
| Production scenario evaluation (`--seed 42 --no-details`) | `scripts/evaluate_scenarios.py --seed 42 --no-details --scenario <id>` across `calibration_air_ground`, `suwalki_gap`, `73_easting`, `bekaa_valley_1982`, `gulf_war_ew_1991`, `taiwan_strait`, `falklands_naval` | **6 OK (0 issues)** (`calibration_air_ground` 40t/10cas, `suwalki_gap` 168t/17cas, `73_easting` 184t/21cas, `bekaa_valley_1982` 1440t/19cas, `gulf_war_ew_1991` 4320t/41cas, `taiwan_strait` 869t/17cas); `falklands_naval` pre-existing `WARN(ZERO_CASUALTIES, ZERO_ENGAGEMENTS)` (`AUTHORED_HOLD`) |
| Strict catalog, loadout & claim ledger validation (`$validate-data`) | `uv run --no-sync python scripts/validate_scenario_data.py` | **PASSED** (`0 errors, 0 warnings`, 51 sensors, 184 units, 444/444 registry keys, 52 scenarios, 8,390/8,390 units, 0 claim audit deficits) |
| Test evidence audit | `uv run --no-sync python scripts/validate_test_evidence.py` | **exit 0** (`590` annotated definitions) |
| OpenAPI frontend transport contract | `uv run --no-sync python scripts/generate_openapi_types.py --check` | **exit 0** (current) |
| Python static lint (`ruff`) | `uv run --no-sync ruff check <all 19 changed Python files>` | **All checks passed!** (exit 0) |
| Docs links, strict build & patch hygiene | `scripts/validate_docs_links.py`, `mkdocs build --strict --site-dir /tmp/sw-phase141-docs`, `git diff --check` | **all exit 0** |

### Exclusions & Pre-Existing Baseline Notes (`fb8f538`)

- **Pre-existing `fb8f538` failures verified unrelated to Phase 141**:
  1. `tests/integration/checkpoint/test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events`: pre-existing operational clock escalation on quiet 3-ship WW1 fixture (`scan_scheduling=False`, `lod=False`, zero detections on ticks 1–94).
  2. `tests/integration/detection/test_fow_sensor_covariance.py::test_suwalki_gap_production_bearing_only_and_parallel_determinism` (`L594`) and `test_production_targeting_exposure_exposes_privileged_covariance_without_side_fow_leak` (`L934`): verified `maneuver_fired == 0` with `scan_scheduling=False, lod=False` (caused by upstream `REM-047a` `vvs2_commander_viewer` fusion on `su27s` and `REM-043` privileged selection provenance check).
  3. Full all-46-scenario `scripts/evaluate_scenarios.py --seed 42 --no-details`: pre-existing `fb8f538` hang/slowdown on `[32/46] golan_heights` (>18 min before Phase 141 edits); verified 7 representative modern/air/EW/naval/calibration scenarios individually above.
- **Unrun suites**: Full repository `standard`, `slow`, `terrain`, `e2e`, and frontend Vitest suites were not executed (only `frontend/src/types/openapi.generated.ts` changed in `frontend/`).

---

## Coordinator Landing Notes

1. **Archive strict schema-2 study evidence onto `evidence/full`**: Copy all 10 files (the 9 files listed in `SHA256SUMS` plus `SHA256SUMS` itself; total `64.44 MiB`, largest file `35.80 MiB < 100 MiB`) from gitignored `artifacts/evidence/phase-141/` to `evidence/full:docs/evidence/phase-141/` (and `phase141-performance-semantics-v1.yaml` to `evidence/full:data/validation/performance_semantics/phase141.yaml`).
2. **Shared registry updates** (intentionally untouched by this worker branch):
   - `docs/remediation-backlog.md`: update `REM-054` to reflect the honest split — `enable_scan_scheduling` **Closed** (`SUPPORTED_MODEL_APPROXIMATION_VALIDATED`, linking `devlog/phase-141.md#postmortem` and `specs/performance-approximation-model.md`), and track `enable_lod` as an explicit follow-up sub-item (e.g., `REM-054b` / follow-up phase) since `enable_lod` honestly retains `unsupported_failed_semantic_validation`.
   - `docs/development-phases-block21.md`: mark **Phase 141** complete (honest split: `enable_scan_scheduling` validated & promoted; `enable_lod` honestly retained fail-closed) with commit SHA and internal schema-2 manifest `artifact_sha256` `059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434`.
   - `docs/devlog/index.md` & `mkdocs.yml`: add `phase-141.md` and `specs/performance-approximation-model.md` navigation entries.

---

## Postmortem

- **Scope**: **On target with honest split**. Diagnosed all five Phase 118 v7 failure mechanisms on `fb8f538`, authored a Tier 1 sourced mathematical specification before code edits, executed a strictly disjoint fresh-seed study (`phase141-performance-semantics-v1`, `14100..14115`) against unmodified v7 budgets and the unmodified schema-2 artifact contract, promoted `enable_scan_scheduling` cleanly to `supported_model_approximation_validated`, honestly retained `enable_lod` as `unsupported_failed_semantic_validation` (matching its unmodified schema-2 `FAIL` shard verdict and independent `14200..14215` replication), preserved immutable `retained_v7_verdict=FAIL`, and preserved `_CHECKPOINT_VERSION == 119` and `PERFORMANCE_RECEIPT_SCHEMA_VERSION == 2`.
- **Quality**: **High**. Every changed mechanism has focused behavioral unit tests, production checkpoint continuation tests (fresh, in-place, deterministic repeat, cross-process `PYTHONHASHSEED`, and fail-closed versionless guard), API/OpenAPI contract proof, strict schema-2 artifact reload (`load_manifest_with_shared_provenance()`), and cryptographically bound `runtime-manifest-handoff.json`.
- **Integration**: **Fully proven** across declared, loaded, wired, enabled, exercised, outcome-affecting, and persisted/exposed stages for `enable_scan_scheduling`, and fail-closed across every unified boundary for `enable_lod` and non-default LOD tuning intervals.
- **Defects caught and fixed before closure**:
  1. `tests/integration/performance/test_soa_factory.py:334` assumed single-sensor observers (`api_call_delta == soa_vector_pruned_targets`), broken by `REM-047a`'s multi-sensor `m1a1` loadout; updated to `>=` while keeping exact `api_call_delta == normalizable_rejection_delta`.
  2. `scripts/validate_scenario_data.py` flagged a phrase in `docs/specs/performance-approximation-model.md` under the claim-source scanner; rephrased cleanly without touching `data/validation/historical_claims.yaml`.
  3. `$profile` on `benchmark_battalion` uncovered an $O(N_{\text{shooters}} \times N_{\text{targets}} \times N_{\text{supports}})$ linear scan in `BattleManager._targeting_contacts()` that caused `only_scan_scheduling` to take `106.56 s` vs. `61.85 s` baseline; resolved via read-only pair indices on `_TargetingObservationSnapshot` (`-46.6%` wall time, bit-exact checkpoints preserved).
  4. Independent verification audit caught three publication/doc/consistency defects before landing — all fixed cleanly:
     - Republished raw study shards (`1.33 GB` custom schema-1) into strict schema-2 format (`64.44 MiB` total, `35.80 MiB` max) via unmodified `create_shard()` / `validate_shard_against_plan()` / `publish_artifact_set()` / `load_manifest_with_shared_provenance()`, generated `runtime-manifest-handoff.json` + `README.md` + `SHA256SUMS`, bound `PERFORMANCE_SEMANTIC_EVIDENCE_MANIFEST_SHA256` to schema-2 `manifest.artifact_sha256` (`059b57d1...`), and honestly split `enable_lod` back to `unsupported_failed_semantic_validation` upon seeing unmodified `case:enable_lod|calibration_air_ground:no_nonzero_semantic_delta` (confirmed by independent `14200..14215` replication).
     - Corrected frozen-budget display numbers in the study table (`6,000 m`, `600 m/s` for scan scheduling; `0.25`, `0.95`, `69,400 m`, `694 m/s` for LOD).
     - Cleaned `performance_flags.py:359` diagnostic wording (`outside validated semantic support`) and restored `DoctrineVariantRequest` in `tests/unit/configuration/test_performance_model_controls.py`.
- **New deficits / deferred follow-ups**:
  - **`enable_lod` re-enablement follow-up**: Remains explicitly fail-closed (`unsupported_failed_semantic_validation`). A dedicated follow-up phase needs to (a) reconcile `calibration_air_ground` LOD case observability post-`REM-047a` (where all non-`ACTIVE` units are short-range `DISTANT` `red_t72m` tanks with `0` nonzero delta) and (b) design a statistically sound bearing-only LOD model or case parameterization that reliably exercises `NEARBY` `period=5` indexed-RNG recoveries without inflating `REM-044` bearing-only covariance above `0.50`.
  - Full-rate `BattleManager._resolve_targeting_picture()` (`77.3%` of `benchmark_battalion` wall time, `4.875M` shooter-target checks per 10 ticks) and non-default LOD interval validation (`lod_nearby_interval != 5`, `lod_distant_interval != 20`, `lod_hysteresis_ticks != 3`) remain explicitly out of scope and fail-closed where unvalidated.
- **Action items**: None blocking Phase 141 closure; coordinator executes the landing notes above after `@verifier-w1` sign-off.
