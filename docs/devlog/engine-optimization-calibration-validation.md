# Engine Optimization, Guarded Calibration, and Multi-Era Empirical Backtests

**Status:** **Complete**  
**Frozen engine baseline:** `f6820a1` (execution baseline `83212d9`)  
**Scope:** Engineering program spanning Wave A (bit-exact hot-path acceleration), Wave B (brigade hot-path acceleration, domain-aware aerial/naval LOS + Phase 129 naval/Falklands directors, v120 deduplicated checkpoints), Wave C (7 unhacked guarded flagship scenario calibrations), and Wave D (5 new multi-era zero-override independent backtest studies + re-execution of `reveille_engagement_1991.phase135.v3`).

---

## 1. Massive-Campaign Engine Optimization (Waves A & B)

All runtime optimizations were executed in disjoint slices, verified independently for byte-exact SHA-256 parity (`checkpoint_sha256`, `events_sha256`, `rng_sha256`, `receipt_sha256`, and cross-process `PYTHONHASHSEED=1` vs `999`), and measured uncontended (`warmup=1, reps=3`, `seed=42`, single-thread BLAS/OMP, `strict_mode=True`) against `17752d5`:

| Scenario & Preset | `17752d5` Median | Frozen `f6820a1` Median | Speedup | Peak RAM (`tracemalloc`) | Checkpoint Bytes (`v119 -> v120`) |
|---|---:|---:|---:|---:|---:|
| `benchmark_battalion` (`all_disabled`, 1,000u, 10t) | 52.46s | **4.81s** | **10.90×** | 61.18 → 60.41 MiB | 211.3 MiB → 26.1 MiB |
| `benchmark_battalion` (`all_exact`, 1,000u, 10t) | 41.80s | **4.12s** | **10.14×** | 61.22 → 57.35 MiB | 211.3 MiB → 26.1 MiB |
| `benchmark_battalion` (`all_supported`, 1,000u, 10t) | 49.52s | **5.16s** | **9.59×** | 69.93 → 57.46 MiB | 212.4 MiB → 26.1 MiB (**8.13×** smaller) |
| `benchmark_brigade` (`all_supported`, 5,000u, 5t) | 43.10s | **7.56s** | **5.70×** | 338.64 → **228.39 MiB** (-110.3 MiB) | 634.0 MiB → **64.5 MiB** (**9.83×** smaller) |
| `suwalki_gap` (`default`, full) | 5.92s | **0.61s** | **9.66×** | 12.96 → 12.38 MiB | 6.54 MiB → 4.62 MiB |
| `korean_peninsula` (`default`, full) | 5.72s | **1.99s** | **2.88×** | 13.25 → 12.81 MiB | 6.12 MiB → 4.6 MiB |

### Architectural Changes Landed
1. **Wave A Slice 1 (`00d4464`) — Targeting & Clustering**: Observer-indexed FOW candidate pruning (eliminating spurious pre-movement un-witnessed `_los_cache` 200 m cell aliasing on `suwalki_gap`), per-side invariant hoisting, fast scalar/enum paths in `tactical_targeting.py` and `loadout_contracts.py`, and `cKDTree.query_pairs` replacing Shapely STRtree clustering.
2. **Wave A Slice 2 (`08a0767`) — Terrain & LOS**: Zero-copy `memoryview` heightmap/vegetation views, pure-Python grid clamping, fused vectorized terrain & vegetation ray marches, and pickle/deepcopy view reconstruction.
3. **Wave A Slice 3 (`f9f43d5`) & Wave B1 (`f6820a1`) — Detection, Fusion, Cadence & Indexed RNG**: O(1) cadence lookups, analytical 2×2 and 4×4 Cholesky PSD checks with `eigvalsh` overflow/boundary fallback, `_ReusablePhilox` + lazy interval records with fail-closed validation and `__hash__`, indexed retained support pruning, and compact value-based scan-history live digests (cutting `benchmark_brigade` cProfile calls from `66.22M` to `32.79M`).
4. **Wave A Slice 4 (`3acbae9`) — Movement, Diagnostics & SoA**: Vectorized strategic/tactical nearest-enemy lookups preserving exact IEEE-754 left-to-right summation, memoized batch membership validation, `cKDTree` closing-range check (`-56.8 MiB` broadcast spike eliminated), and flat-list `UnitArrays.from_units`.
5. **Wave B2 (`27e5c03`) — Domain-Aware Aerial/Naval LOS & 7 Naval/Falklands Phase 129 Directors**:
   - Replaced hardcoded `(1.8 m, 0.0 m)` LOS heights across `_update_interval_fog_of_war`, `_targeting_los_visible`, and EM radar horizon calculations with pure deterministic `_resolve_unit_los_height_m(unit, is_observer=...)` (retaining exact `1.8 m / 0.0 m` for `GROUND`/`SUBMARINE`, sourced masthead/superstructure heights for `NAVAL`, and actual altitude or tactical operating floor for `AERIAL`).
   - Authored Phase 129 fire-control directors on `type42_destroyer`, `type22_frigate`, `ddg51`, `idf_saar5`, `sovremenny`, `sea_harrier`, and `super_etendard` (`444/444` registry keys).
   - Unblocked air/naval combat in production (`seed=42`): `falklands_naval` `0 -> 30` engagements (`am39_exocet`, `defa553_30mm`), `falklands_san_carlos` `0 -> 20` engagements, `bekaa_valley_1982` `Blue 46/46 ACT, Red 19/19 DIS, 120 agm65_maverick`, `gulf_war_ew_1991` Blue losses `12 DST -> 2 DST`, `khafji` (100t trace) `0 -> 24` engagements (`0` Blue routs).
6. **Wave B3 (`7e32401`) — Checkpoint v120 `MovementDiagnostics` Deduplication**:
   - Bumped `_CHECKPOINT_VERSION = 120` (with fail-closed v118/v119 migration support) and moved repeated per-unit `targeting_membership` lists into a canonical sorted top-level `targeting_memberships` lookup table referenced by `targeting_membership_ref`, cutting `targeting_memberships` on `benchmark_brigade` from `~597.2 MiB` to `57.6 KiB` (`10,858×` smaller; total checkpoint `634.0 MiB -> 64.5 MiB`) and preserving linear `O(N)` scaling.

---

## 2. Guarded Scenario Calibration (Wave C)

Seven flagship scenarios across 5 eras had **all** legacy physical hacks (`hit_probability_modifier`, `target_size_modifier*`, `*_force_ratio_modifier`, extreme `destruction_threshold`/`disable_threshold`/`thermal_contrast`) and dead keys (`morale_check_interval`) stripped, keeping only wired `CalibrationSchema` doctrinal/morale parameters tuned on disjoint 10-seed tuning intervals (`20100..21309`) and evaluated once on fresh 30-seed held-out intervals (`20200..21429`) via `SimulationRuntimeFactory`:

| Scenario (`commit`) | Hacks Removed | Held-Out Seeds (`n=30`) | Key Held-Out Outcome vs Unhacked Control | Honest Stopping-Rule Disposition |
|---|---|---|---|---|
| `debecka_pass` (`e52e20c`) | `6.25×` `frm`, `thermal_contrast=1.5`, `dest=0.4`, dead key | `20200..20229` | `win_blue 30/30`, `blue_dst 11.27 -> 1.33` (`0` SF ODA killed), `red_arm_neu 8.47/11`, `0` zero-eng | Honest stop (`23/30` strict 6-way); documented 1-round Javelin / `bounding_box` / single-sortie CAS gaps |
| `golan_campaign` (`e52e20c`) | `hit_prob=1.5`, `4.5×` `tsm`, `dest=0.2`, `max_eng=5`, dead key | `20400..20429` | Flipped `0/3` Red -> **`30/30` Blue**, median ratio **`4.82:1`**, `0` zero-eng | **PASS (`25/30 = 83.3% >= 80%`)**; pre-existing 36h/72h `m1a1` ORBAT anachronism noted |
| `normandy_bocage` (`2eb2c45`) | `hit_prob=0.8`, `tsm=0.5`, `frm=1.3`, `dest=0.4`, dead key | `20600..20629` | Eliminated 15-tick `0`-eng instant cap -> `270.7` mean eng, `155.6` ticks, `win_us 7/30` | Honest stop; documented `hilly_defense` hedgerow / Sherman-vs-PzIV / zero-enemy movement-halt gaps |
| `stalingrad` (`2eb2c45`) | `hit_prob=1.2`, `tsm=0.4`, `frm`, `dest=0.3`, dead key | `20800..20829` | Flipped German -> **`30/30` Soviet**, `24/30 >= 1800s` (48h/96h reinforcements), `223.5` mean eng | Honest stop; documented anachronistic invincible `tiger_i` (`0/30` killed/disabled) & `count_disabled` VC gap |
| `cambrai` (`6f0808d`) | `hit_prob=1.5`, `4.5×` `tsm`, `dest=0.3`, dead key | `21000..21029` | Eliminated `30/30` `0`-eng surrenders -> **`30/30` British**, `22.7` mean eng (`0` zero-eng) | **PASS (`29/30 = 96.7% >= 80%`)**; missing German `fk96_battery` AT gun & Mark IV 800m standoff noted |
| `waterloo` (`6f0808d`) | Full **`11.25×`** hack, `hit_prob=1.2`, `dest=0.3`, dead key | `21200..21229` | Unhacked `4/30` -> **`28/30` (`93.3%`) British**, `137.1` mean eng, `fr_frac 0.536`, `br_frac 0.156` | Honest stop (`20/30` strict 4-way: 8/30 British wins had `0/9` loss); documented missing Prussian IV Corps & artillery/cavalry engagement gap |
| `austerlitz` (`6f0808d`) | Full **`11.25×`** hack, `hit_prob=1.2`, `dest=0.3`, dead key | `21400..21429` | Minimal 4 doctrinal keys -> **`30/30` French**, `114.1` mean eng, `coal_frac 0.967`, `fr_frac 0.117` | **PASS (`29/30 = 96.7% >= 80%`)**; pre-existing `british_line_infantry` Coalition proxy noted |

*Scope boundary:* Calibrated `calibration_overrides` scenarios remain non-independent calibration records and do not alter their ledger dispositions.

---

## 3. Multi-Era Independent Backtest Portfolio (Wave D & `REM-047b` Closure)

Five new zero-`calibration_overrides` scenarios with non-superimposed manual deployment, disjoint Tier 1/2 authoring vs validation sources, and predeclared study plans (`predeclaration_revision: 8b714f2`) were executed on clean commit `83212d9` (`dirty: false`) alongside unchanged `reveille_engagement_1991_phase135.yaml`:

| Study ID | Scenario & Era | Held-Out Seeds | Joint Outcome | Natural Terminal | Clopper-Pearson 95% LCB | Packaged Artifact SHA-256 (prefix) |
|---|---|---|---:|---:|---:|---|
| `reveille_engagement_1991.phase135.v3` | `reveille_engagement_1991` (Modern 1991) | `13700..13739` | `40/40` | `40/40` | `0.9278` | `158a92ca6cc9` |
| `73_easting_echelon_1991.phase143.v1` | `73_easting_echelon_1991` (Modern 1991, `REM-047b`) | `14300..14339` | `40/40` | `40/40` | `0.9278` | `57a856ad25d4` |
| `allied_force_air_1999.phase144.v1` | `allied_force_air_1999` (Modern 1999 BVR Air) | `14400..14439` | `40/40` | `40/40` | `0.9278` | `451851d54044` |
| `sidi_bou_zid_1943.phase145.v1` | `sidi_bou_zid_1943` (WW2 1943 Armor/AT) | `14500..14539` | `40/40` | `40/40` | `0.9278` | `5a2b2b32eb38` |
| `valley_of_tears_1973.phase146.v1` | `valley_of_tears_1973` (Cold War 1973 Optical Armor) | `14600..14639` | `40/40` | `40/40` | `0.9278` | `f62923fabba8` |
| `maida_1806.phase147.v1` | `maida_1806` (Napoleonic 1806 Linear Infantry) | `14700..14739` | `40/40` | `40/40` | `0.9278` | `51f5fd0c1b2b` |

- **`REM-047b` Closure**: `73_easting_echelon_1991.phase143.v1` (3-km echeloned Iraqi 70E/72E/73E T-72M/BMP-1/BMP-2 deployment, `threshold: 0.90` with `count_disabled: true`, zero `calibration_overrides`, independent IDA D-1110 + Biddle 1996 interval envelopes) achieved `40/40` natural-terminal held-out coverage (`LCB95 = 0.9278 >= 0.80`) without altering the frozen Phase 117 `73_easting` scenario or artifact.
- All six studies are packaged under `data/validation/packaged_evidence/` and explicitly accepted in `data/validation/historical_claims.yaml` with zero code/data drift relative to execution commit `83212d9`.
