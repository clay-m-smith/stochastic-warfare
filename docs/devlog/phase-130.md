# Phase 130 — REM-043 Availability-Aware Threat Selection

- **Date**: 2026-12-17
- **Base commit**: `6e812c6` (`13/23` remediation items landed, including prerequisites Phase 122 / `REM-035` disjoint multi-battle membership and Phase 129 / `REM-042` authored weapon-mount and director topology)
- **Remediation closed**: `REM-043` (*Target threat scoring ignores current weapon, ammunition, and fire-control availability*)
- **Specification**: [Sensing-Aware Tactical Standoff & Phase 130 Availability-Aware Threat Selection](../specs/sensing-aware-tactical-standoff.md#phase-130-rem-043-availability-aware-threat-selection)
- **Checkpoint version**: `119` (`_CHECKPOINT_VERSION == 119` unchanged)

## Problem & production RED on `6e812c6`

Before Phase 130, `BattleManager._score_target()`, `_targeting_candidate_for_contact()`, `_resolve_targeting_decision()`, and `_arbitrate_engagement_intents()` ranked candidate hostile targets without an explicit availability-aware selection contract across weapon operability, fireable ammunition, fire cooldown, sensing/fire-control serviceability, and target-domain compatibility:

1. **Cooling-down high-threat weapon starvation**: When a `us_m2a3_bradley` fired its TOW-2 ATGM at a distant `t72m` on tick 1 (30 s reload cooldown) while an `iraqi_mtlb` remained immediately serviceable via `m242_bushmaster`, tick 2 selected `tow2_atgm` on cooldown instead of engaging the serviceable `m242_bushmaster` target.
2. **Permanently unsupported high-threat dominance**: When a `t72m` faced an unsupported aerial `f16c` (`TARGET_DOMAIN_UNSUPPORTED`) alongside an out-of-range ground `iraqi_mtlb` (`OUTSIDE_PHYSICAL_RANGE` / `TEMPORARILY_UNAVAILABLE`), the legacy scorer selected the permanently unsupported aircraft (`red_f16c_0000`) over the temporarily unavailable ground target (`red_iraqi_mtlb_0001`).
3. **Ground-truth loadout leakage under fog of war**: Under `enable_fog_of_war=True`, `_score_target()` directly read `ctx.unit_weapons.get(target.entity_id, [])` and ground-truth unit attributes (`target_value`), allowing hidden enemy weapon changes to alter the shooter's target score (`0.346474` vs `0.902277` on identical undetected/unidentified `t72m` targets when one target's hidden live weapons were stripped).
4. **Multi-director failure masking**: On multi-director ships (`ww2/iowa_bb`), an offline optical director could mask an operational but range-limited Mk 13 radar director (`FIRE_CONTROL_SENSOR_OFFLINE` instead of `FIRE_CONTROL_RANGE_EXCEEDED`).
5. **Phantom 1,000 m fallback range**: `_score_target()` defaulted `best_wpn_range` to `1000.0` even when the shooter had zero operational or domain-compatible weapons, producing non-zero composite scores for unserviceable targets.

All four behavioral RED tests in `tests/integration/targeting/test_availability_aware_selection.py` failed on clean base `6e812c6` before any production edits (`assert 'tow2_atgm' == 'm242_bushmaster'`, `assert 'red_f16c_0000' == 'red_iraqi_mtlb_0001'`, `0.346474 != 0.902277`, and `FIRE_CONTROL_SENSOR_OFFLINE != FIRE_CONTROL_RANGE_EXCEEDED`).

## Authoritative military & mathematical sourcing (`$research-military`, `$research-models`)

- **Tier 1 military doctrine**:
  - U.S. Army *FM 3-21.8* (*The Infantry Rifle Platoon and Squad*, Ch. 2 / §2-63): direct-fire target acquisition, target precedence, engagement criteria, and weapon-system criteria requiring a match between available weapon/ammunition/fire-control capability and target class before engaging.
  - U.S. Army *ATP 3-20.15* (*Tank Platoon*) and *FM 3-90* (*Tactics*): Most Dangerous / Dangerous / Least Dangerous target prioritization applied within engageable target sets.
  - USMC *MCTP 3-01C* (p. 1-6): usable direct-fire range bounded by weapon, sight, and observation conditions.
  - Joint Chiefs of Staff *JP 3-60* (*Joint Targeting*) and *JP 3-01* (*Countering Air and Missile Threats*): weapons-target pairing requires engagement feasibility (compatible weapon domain, live ordnance, operational fire control) as a strict prerequisite to relative threat priority.
- **Tier 2 mathematical / operations research models**:
  - Fishburn, P. C. (1974), "Lexicographic Orders, Utilities and Decision Rules: A Survey," *Management Science* 20(11):1442–1471, DOI [`10.1287/mnsc.20.11.1442`](https://doi.org/10.1287/mnsc.20.11.1442) — formal non-compensatory lexicographic dominance where feasibility tier strictly precedes compensatory threat/value/distance utility.
  - Roux, J. N., & van Vuuren, J. H. (2007), "Threat evaluation and weapon assignment decision support: A review of the state of the art," *ORiON* 23(2):151–187, DOI [`10.5784/23-2-54`](https://doi.org/10.5784/23-2-54) — separation of Threat Evaluation (TE) from constrained Weapon Assignment (WA).
  - Paradis, S., Benaskeur, A., Oxenham, M., & Cutler, P. (2005), "Threat evaluation and weapon allocation in network-centric warfare," *Proc. 7th Int. Conf. Information Fusion* (FUSION 2005), pp. 1078–1085 — TEWA under partial/uncertain sensor track knowledge (FOW-clean scoring basis).
  - Ahuja, R. K., Kumar, A., Jha, K. C., & Orlin, J. B. (2007), "Exact and Heuristic Algorithms for the Weapon-Target Assignment Problem," *Operations Research* 55(6):1136–1146, DOI [`10.1287/opre.1070.0440`](https://doi.org/10.1287/opre.1070.0440) and Kline, A., Ahner, D., & Hill, R. (2019), "The Weapon-Target Assignment Problem," *Computers & Operations Research* 105:226–236, DOI [`10.1016/j.cor.2018.10.015`](https://doi.org/10.1016/j.cor.2018.10.015) — feasible assignment domain precedes objective maximization.

## Implementation summary

### 1. Strict typed selection contract & provenance (`stochastic_warfare/simulation/tactical_targeting.py`)

- Added `TargetingDisposition.WEAPON_ON_COOLDOWN` (bringing the closed disposition enum to 36 values; dynamically picked up by `api/schemas.py` without modifying `api/*`).
- Added `TargetingAvailabilityTier` (`SERVICEABLE` rank `0`, `TEMPORARILY_UNAVAILABLE` rank `1`, `PERMANENTLY_UNSUPPORTED` rank `2`, `NO_SOLUTION` rank `3`), `targeting_availability_tier()`, and `targeting_availability_tier_rank()` with an import-time disjointness and total-partition assertion covering every `TargetingDisposition` member.
- Added `TargetSelectionPolicyMode` (`threat_scored`, `closest`, `nearest`), `ThreatScoreBasis` (`NONE`, `FULL_INFORMATION`, `FOW_CONTACT_DETECTED`, `FOW_CONTACT_CLASSIFIED`, `FOW_CONTACT_IDENTIFIED`), and frozen dataclass `TacticalSelectionProvenance` enforcing:
  - exact disposition-to-tier agreement;
  - strict tier dominance (`TEMPORARILY_UNAVAILABLE` rejects if `serviceable_candidate_count > 0`; `PERMANENTLY_UNSUPPORTED` rejects if any higher-tier candidate exists; `NO_SOLUTION` requires `evaluated_candidate_count == 0`, `selected_target_id is None`, `ThreatScoreBasis.NONE`, and zero score scalars);
  - candidate-count conservation (`evaluated == serviceable + temporarily_unavailable + permanently_unsupported`);
  - strict FOW basis enforcement (`fog_of_war_enabled=True` requires `FOW_CONTACT_*`; `False` requires `FULL_INFORMATION`);
  - exact algebraic composite-score identity `(threat * pk * value) / distance_penalty` (`rel_tol=1e-9, abs_tol=1e-9`).
- Preserved `TacticalTargetingDecision`'s exact 44-field schema (required by `api/schemas.py::PrivilegedTargetingDecision` `extra="forbid"` and `movement_diagnostics.py`) and bound `TacticalSelectionProvenance` 1-to-1 on `TacticalTargetingPicture.selection_provenances`, `TacticalTargetingRuntime.selection_provenance_for()`, `latest_selection_provenances()`, and v119 picture state (`_picture_to_state` / `_picture_from_state`) without bumping `_CHECKPOINT_VERSION`.

### 2. Availability-aware selection & FOW-clean scoring (`stochastic_warfare/simulation/battle.py`)

- Added `_TargetScoreBreakdown`, `_within_tier_disposition_rank`, `_fow_classify_contact_category`, `_fow_doctrinal_threat_score`, and `_targeting_weapon_cooldown_ready` (honoring directed-energy `cooldown_multiplier` via `WeaponInstance.can_fire_timed()`).
- Updated `_targeting_fire_control()` to separate authored `director_rejections` from fallback `direct_visual_rejections` and rank authored director rejections by `TargetingAvailabilityTier` first (so operational range-limited directors beat offline directors on multi-director platforms without displacing Phase 129 authored director semantics).
- Updated `_targeting_candidate_for_contact()` to evaluate permanent domain/fire-control gates before transient range and cooldown gates, emit `WEAPON_ON_COOLDOWN` when a ready solution is on reload cooldown, preserve `WEAPON_RESERVED` attachments inside availability-tier ranking (`reserved_resolutions`) rather than discarding them whenever another weapon enters `usable`, and rank candidate weapons across five stages (`0=SERVICEABLE`, `1=WEAPON_ON_COOLDOWN`, `2=in-physical-range TEMPORARILY_UNAVAILABLE` including in-range `WEAPON_RESERVED`, `3=out-of-physical-range TEMPORARILY_UNAVAILABLE` with valid or non-visibility-blind fire control including out-of-range `WEAPON_RESERVED`, `4=PERMANENTLY_UNSUPPORTED` and doubly-blocked `VISIBILITY_LIMITED` + out-of-physical-range undirected visual backup weapons).
- Updated `_resolve_targeting_decision()` and `_arbitrate_engagement_intents()` to enforce strict 3-tier cross-target lexicographic dominance (`SERVICEABLE` > `TEMPORARILY_UNAVAILABLE` > `PERMANENTLY_UNSUPPORTED`, plus explicit `NO_SOLUTION`) before mode-specific scoring/distance ranking and canonical deterministic tie-breakers (`target_side`, `target_id`, `solution_identity`).
- Refactored `_score_target()` via `_compute_target_score_breakdown()` to:
  - eliminate ground-truth `ctx.unit_weapons[target.entity_id]` and hidden target-attribute reads whenever `enable_fog_of_war=True` (reading strictly from the shooter side's current `SideWorldView` `ContactInfo`);
  - remove the legacy phantom `1000.0` m fallback range so inoperable or domain-incompatible weapons yield `weapon_range_m == 0.0` and `composite_score == 0.0`.
- Updated `_intent_ammunition()` and `_revalidate_tactical_engagement()` so cooldown checking matches `_targeting_candidate_for_contact()`'s exact causal permanence ordering (after domain, sensing, fire-control, and range gates).
- Zero physical-data or scenario-calibration parameters were altered.

### 3. Live checkpoint bindings & privileged-only exposure (`context_checkpoint.py`, `targeting_exposure.py`)

- Extended `context_checkpoint._validate_targeting_live_bindings()` to require `selection_provenances` on non-empty pictures, verify `selection_mode` and `fog_of_war_enabled` against calibration, and verify `weapon_range_m`, `pk_component`, and `distance_penalty` against live decision weapon/geometry values atomically on restore.
- Extended `TargetingExposureBundle` with `privileged_selection_provenance: tuple[TacticalSelectionProvenance, ...] = ()` validated 1-to-1 in canonical key order against `privileged.decisions`, emitted strictly at privileged storage root `"privileged_selection_provenance"` in `to_wire()`, captured in `capture_targeting_exposure()`, and decoded/validated in `decode_stored_targeting_exposure()` with zero fields leaked into `side_fow`.

## Completion Evidence Matrix

| Gate | Status | Evidence & Locators |
|---|---|---|
| **D** (Data / Schema) | **Yes** | Closed 4-tier `TargetingAvailabilityTier` exact-total partition over all 36 `TargetingDisposition` values (including `WEAPON_ON_COOLDOWN`), `TargetSelectionPolicyMode`, `ThreatScoreBasis`, and `TacticalSelectionProvenance` invariants in `stochastic_warfare/simulation/tactical_targeting.py`; proven (including 1-to-1 spec-vs-code disposition enumeration check) in `tests/unit/simulation/test_targeting_availability_contract.py` (7 tests). |
| **L** (Loader / Construction) | **Yes** | Production `SimulationRuntimeFactory` / `ScenarioLoader` calibration `target_selection_mode` & `enable_fog_of_war` binding and `TacticalTargetingRuntime` provenance ownership verified across `threat_scored`, `closest`, and `nearest` modes in `tests/integration/targeting/test_availability_aware_selection.py` and `tests/integration/checkpoint/test_targeting_continuation.py`. |
| **W** (Wiring / Production Loop) | **Yes** | `BattleManager._resolve_targeting_decision()`, `_resolve_targeting_picture()`, `_targeting_candidate_for_contact()`, `_targeting_fire_control()`, `_compute_target_score_breakdown()`, `_score_target()`, `_arbitrate_engagement_intents()`, and `_revalidate_tactical_engagement()` in `stochastic_warfare/simulation/battle.py` consume and publish the single typed selection contract and provenance through `SimulationEngine` / `RuntimeSession.step()`. |
| **E** (Enabled vs Disabled Control) | **N/A** | Availability-aware threat selection is a mandatory production targeting invariant rather than an optional runtime feature flag (same classification as Phase 129 / `REM-042`); explicit `target_selection_mode` (`threat_scored` / `closest` / `nearest`), `fog_of_war` (`False` / `True`), and operational-vs-degraded/offline/empty/cooldown controls verify every behavioral branch. |
| **X** (Execution & Behavioral Fidelity) | **Yes** | Real catalog behavioral proofs via `SimulationRuntimeFactory` / `SimulationEngine` in `tests/integration/targeting/test_availability_aware_selection.py` (15 tests): cooldown vs serviceable (`us_m2a3_bradley` TOW-2 vs M242), temporarily unavailable vs permanently unsupported (`t72m` vs `f16c` + `iraqi_mtlb`), out-of-physical-range directed weapon vs offline-director primary (`us_m2a3_bradley` CIV/M242 vs offline IBAS/TOW-2), `WEAPON_RESERVED` vs offline-director primary (`us_m2a3_bradley`), multi-director tier ranking (`ww2/iowa_bb`), empty ammo & offline IBAS vs serviceable CIV/M242, offline primary 120 mm vs serviceable coax (`challenger2`), degraded vs blind thermal sight (`challenger2` authored `effective_range_m=3000.0` standoff hold vs advance + zero engagements), cross-mode domain mismatch (`threat_scored`/`closest`/`nearest`), all-unsupported explicit non-authorizing outcome, reordered-roster invariance + deterministic tie-breaks + RNG preservation, and FOW non-leakage. |
| **O** (Observability & Failure Boundaries) | **Yes** | `TacticalTargetingRuntime.selection_provenance_for()`, `TargetingExposureBundle.privileged_selection_provenance`, privileged storage root `"privileged_selection_provenance"` round-trip in `decode_stored_targeting_exposure()`, zero leakage into `side_fow` (verified for both privileged metadata and enemy entity IDs in `test_fow_production_scoring_and_privileged_exposure_zero_side_fow_leak` plus `tests/api/test_targeting_exposure.py`, `tests/api/test_targeting_production.py`, `tests/api/test_replay_authorization_production.py`). |
| **P** (Persistence / Checkpoint Continuation) | **Yes** | Strict v119 (`_CHECKPOINT_VERSION == 119`) fresh and in-place byte checkpoint/restore continuation for both non-FOW cooldown-vs-serviceable and FOW runs matches uninterrupted control byte-for-byte (`checkpoint()`, `latest_selection_provenances()`, `rng_manager.get_state()`), and 7 provenance tamper vectors fail closed atomically leaving live checkpoint untouched and retryable (`tests/integration/checkpoint/test_targeting_continuation.py::test_phase130_availability_selection_v119_fresh_and_inplace_continuation`, `test_phase130_selection_provenance_tamper_rejects_atomically`). |

## Scenario evaluation (`$evaluate-scenarios`, `--seed 42`)

Baseline captured on clean `6e812c6` (`/tmp/phase130-baseline/*.json`) and compared metric-by-metric against Phase 130 (`/tmp/phase130-after/*.json`) via `uv run --no-sync python scripts/evaluate_scenarios.py --scenario "$s" --seed 42 --no-details`:

| Scenario | Baseline (`6e812c6`) | Phase 130 | Classification & Causal Explanation |
|---|---|---|---|
| `cambrai` | OK, 156 ticks, 2 cas, 0 eng, 7/10 moved, `british`, 0 issues | OK, 156 ticks, 2 cas, 0 eng, 7/10 moved, `british`, 0 issues | **UNCHANGED** (all non-timing metrics identical). |
| `jutland` | OK, 185 ticks, 9 cas, 20 eng, 29/29 moved, `british`, 0 issues | OK, 185 ticks, 9 cas, 20 eng, 29/29 moved, `british`, 0 issues | **UNCHANGED** (all non-timing metrics identical). |
| `73_easting` | OK, 360 ticks, 1 cas, 0 eng, 21/71 moved, `blue`, 0 issues | OK, 360 ticks, 1 cas, 0 eng, 21/71 moved, `blue`, 0 issues | **UNCHANGED** (all non-timing metrics identical). |
| `suwalki_gap` | OK, 51 ticks, 16 cas, 65 eng, 13/39 moved, `red`, `blocked=6`, `stuck=9`, 0 issues | OK, 108 ticks, 21 cas, 94 eng, 13/39 moved, `blue`, `blocked=0`, `stuck=4`, 0 issues | **EXPECTED CHANGE (IMPROVEMENT)**: mixed ground+air battle; eliminating domain-mismatched aircraft starvation dropped `semantic_blocked_population` `6 -> 0` and `semantic_stuck_population` `9 -> 4`, letting NATO/Russian MBTs actually engage serviceable armor (`rh120_l55_120mm` `13 -> 35`, `l30a1_120mm` `7 -> 20`, `2a46m_125mm` `8 -> 12`). |
| `bekaa_valley_1982` | OK, 46 ticks, 9 cas, 52 eng, 46/65 moved, `blue`, 0 issues | OK, 45 ticks, 7 cas, 27 eng, 46/65 moved, `blue`, 0 issues | **EXPECTED CHANGE**: FOW-enabled scenario (`enable_fog_of_war=True`); removing `_score_target()`'s ground-truth `ctx.unit_weapons` leakage makes undetected/unclassified contacts score with `FOW_CONTACT_DETECTED` instead of hidden enemy loadouts; 0 issues. |
| `taiwan_strait` | OK, 111 ticks, 10 cas, 33 eng, 14/32 moved, `blue`, `stuck=6`, 0 issues | OK, 109 ticks, 10 cas, 33 eng, 14/32 moved, `blue`, `stuck=5`, 0 issues | **EXPECTED CHANGE (IMPROVEMENT)**: same casualties/engagements, `semantic_stuck_population` `6 -> 5`, finishes 2 ticks faster, 0 issues. |
| `debecka_pass` | OK, 2880 ticks, 75 cas, 2349 eng, 83/84 moved, `red`, 0 issues | OK, 2880 ticks, 67 cas, 1375 eng, 83/84 moved, `red`, 0 issues | **EXPECTED CHANGE**: `javelin_clm` (`6 -> 6`), `bomb_rack_generic` (`5 -> 5`), and `at3_sagger` (`12 -> 12`) unchanged; Iraqi BMP-1s no longer hold standoff during 30 s AT-3 cooldown (`WEAPON_ON_COOLDOWN`) and T-55As use serviceable coax `sgmt_762x54r` (`0 -> 13`) while main gun reloads; 0 issues. |

All 7/7 scenarios remain `OK` with `0` issues; no physical-data or scenario-calibration parameters were tuned.

## Review gates

- **`$validate-conventions`**: Verified frozen immutable dataclasses/tuples, canonical sorted keys, strict enum contracts, zero `print()`, zero wall-clock reads, zero `TODO`/`FIXME`, zero edits outside owned Phase 130 paths (and zero edits to `_propagate_ooda_decision`/`_compute_c2_effectiveness` in `battle.py`), and `ruff check` exit 0 across all 7 touched Python files.
- **`$audit-determinism`**: Confirmed zero Python `random`, zero global `np.random`, zero RNG draws added by availability-aware selection or provenance construction, reordered-roster invariance (`test_deterministic_ties_and_reordered_roster_invariance_preserve_rng`), and exact cross-process hash-seed determinism (`PYTHONHASHSEED=1` vs `PYTHONHASHSEED=999`):
  - non-FOW multi-target cooldown run: byte-identical `77,035`-byte v119 checkpoint (`SHA-256 f5c9372f2d1442f6341a842a7c081a2621fee1563df6d26ec54e7076ebbce224`);
  - FOW multi-target run: byte-identical `69,925`-byte v119 checkpoint (`SHA-256 cecb9c8ebc288dedda572ee57189c0576f7de6a2955b92accd37573a3fde402f`).
- **`$simplify`**: Kept `_CHECKPOINT_VERSION == 119` and `TacticalTargetingDecision`'s exact 44-field schema unchanged (matching Phase 131's `privileged_fow_covariance_provenance` sidecar pattern), centralized availability-tier mapping and validation in `tactical_targeting.py`, and shared `_validate_selection_provenance_against_decision()` across `TacticalTargetingPicture` and `TargetingExposureBundle`.
- **`$cross-doc-audit`**: Updated [sensing-aware-tactical-standoff.md](../specs/sensing-aware-tactical-standoff.md#phase-130-rem-043-availability-aware-threat-selection) to document the implemented Phase 130 contract and close the Phase 115 follow-up note for `REM-043`; verified with `scripts/validate_docs_links.py` and `mkdocs build --strict`.

## Verification commands and results

All verification commands ran via `uv run --no-sync` in the Phase 130 share worktree:

1. **Full targeting, loadout, indirect-fire reservation, checkpoint, combat-depth, movement-diagnostics, and API suites (17 paths)**:
   ```bash
   uv run --no-sync pytest \
     tests/unit/simulation/test_tactical_targeting.py \
     tests/unit/simulation/test_targeting_exposure.py \
     tests/unit/simulation/test_targeting_replay_scope.py \
     tests/unit/simulation/test_targeting_availability_contract.py \
     tests/unit/combat/test_combat_depth.py \
     tests/unit/movement/test_targeting_diagnostics.py \
     tests/integration/targeting/ \
     tests/integration/loadout/test_mount_director_topology.py \
     tests/integration/loadout/test_battle_sensor_domains.py \
     tests/integration/loadout/test_weapon_multiplicity.py \
     tests/integration/fires/test_time_on_target_runtime.py \
     tests/integration/checkpoint/test_targeting_continuation.py \
     tests/integration/checkpoint/test_mount_director_continuation.py \
     tests/integration/checkpoint/test_fog_of_war_contacts.py \
     tests/api/test_targeting_exposure.py \
     tests/api/test_targeting_production.py \
     tests/api/test_replay_authorization_production.py \
     -k "not test_contacts_continue_through_coast_loss_redetection_and_events" \
     -q --tb=short
   ```
   Result: **457 passed, 0 failed, 1 deselected** in `530.45s` (`test_contacts_continue_through_coast_loss_redetection_and_events` deselected due to the pre-existing `469f269` `REM-035` 3-side battle morale-cadence interaction on seed `91115`, independent of Phase 130).
2. **Ruff lint on all 7 touched Python files**:
   ```bash
   uv run --no-sync ruff check \
     stochastic_warfare/simulation/battle.py \
     stochastic_warfare/simulation/tactical_targeting.py \
     stochastic_warfare/simulation/targeting_exposure.py \
     stochastic_warfare/simulation/context_checkpoint.py \
     tests/unit/simulation/test_targeting_availability_contract.py \
     tests/integration/targeting/test_availability_aware_selection.py \
     tests/integration/checkpoint/test_targeting_continuation.py
   ```
   Result: `All checks passed!` (exit 0).
3. **Scenario evaluation (`--seed 42`)**: 7/7 scenarios (`cambrai`, `jutland`, `suwalki_gap`, `73_easting`, `bekaa_valley_1982`, `taiwan_strait`, `debecka_pass`) `OK`, `0` issues.
4. **Evidence, docs links, strict MkDocs build, and whitespace hygiene**:
   - `uv run --no-sync python scripts/validate_test_evidence.py` — exit 0
   - `uv run --no-sync python scripts/validate_docs_links.py` — exit 0
   - `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-phase130-docs-site` — exit 0
   - `git diff --check 6e812c6..HEAD` — exit 0

### Exclusions & residual limitations

- **Pre-existing `469f269` (`REM-035`) test interaction**: `tests/integration/checkpoint/test_fog_of_war_contacts.py::test_contacts_continue_through_coast_loss_redetection_and_events` already failed on `6e812c6` because collapsing overlapping 3-side pairwise battles into one battle alters morale-check cadence on seed `91115`; left untouched to preserve strict Phase 130 scope.
- **Not run in this worker slice**: full repository test partitions (`standard`/`api`/`e2e`/`slow-only`/`benchmark-only`/`slow-benchmark`), frontend `npm` checks (no `api/*` or `frontend/*` files changed), full 52-scenario catalog sweep, and Monte Carlo historical backtests.
- **API response schema**: Because `api/*` and `frontend/*` are outside Phase 130 worker ownership and `PrivilegedTargetingDecision` uses `extra="forbid"`, selection provenance is persisted in checkpoint v119 and exposed at the privileged wire storage root `"privileged_selection_provenance"` (`TargetingExposureBundle.privileged_selection_provenance`), while HTTP API router exposure of `"privileged_selection_provenance"` (strictly gated behind privileged auth) can be wired as a thin additive API follow-up if needed without touching simulation core.
- **Legacy `_score_target()` direct callers**: `_score_target()` retains backward compatibility for lightweight mock weapons in `tests/unit/combat/test_combat_depth.py` that omit `ammo_state`, while filtering operational and domain-compatible weapons and never substituting the former phantom `1,000 m` fallback range.

## Coordinator landing updates (shared registries)

After independent verification, update the following shared registry files on `main`:

1. `docs/remediation-backlog.md`: update `REM-043` summary row and `## REM-043` section to **Closed** in Phase 130 (`D=Yes, L=Yes, W=Yes, E=N/A, X=Yes, O=Yes, P=Yes`) linking `[Phase 130 postmortem](devlog/phase-130.md#postmortem)`.
2. `docs/development-phases-block14.md`: update Phase 130 status to **Complete** (`REM-043` closed).
3. `docs/devlog/index.md` and `mkdocs.yml`: add `devlog/phase-130.md` entry.

## Postmortem

### What worked well

- Running behavioral RED tests on clean `6e812c6` surfaced all four real defects immediately—including the subtle FOW `ctx.unit_weapons[target.entity_id]` ground-truth leak and the multi-director `ww2/iowa_bb` failure-masking interaction with Phase 129.
- Inspecting `api/schemas.py::PrivilegedTargetingDecision` (`extra="forbid"`) and `movement_diagnostics.py` early prevented an API-breaking dataclass expansion and led to the clean 1-to-1 `TacticalSelectionProvenance` sidecar pattern (consistent with Phase 131's `privileged_fow_covariance_provenance` and preserving `_CHECKPOINT_VERSION == 119`).
- Capturing clean 7-scenario `$evaluate-scenarios` baselines before editing made every post-change delta (`suwalki_gap` blocked population `6 -> 0`, `bekaa_valley_1982` FOW-clean scoring, `debecka_pass` reload-cooldown behavior) immediately transparent and causally verifiable.

### What caught us and how we fixed it

- Checking weapon cooldown before permanent fire-control/range gates in `_revalidate_tactical_engagement()` initially broke Phase 129's `test_post_movement_revalidation_rejects_disabled_authored_director`; ordering cooldown strictly after domain, sensing, fire-control, and range gates aligned pre-movement targeting and post-movement revalidation under one causal permanence hierarchy.
- `test_fow_optical_history_cannot_exceed_checkpoint_staged_visibility` mutated a checkpoint `decision["disposition"]` without updating its paired `selection_provenances` entry, proving our new 1-to-1 provenance validator catches partial decision tampers fail-closed; syncing the paired provenance entry in that test restored the intended optical-range assertion.
- Independent verification (`#94`) surfaced two subtle within-contact tier-dominance bugs in `_targeting_candidate_for_contact()` (lumping out-of-physical-range directed `TEMPORARILY_UNAVAILABLE` weapons with `PERMANENTLY_UNSUPPORTED` weapons, and discarding `WEAPON_RESERVED` in `rejected` whenever `usable` was non-empty) plus stale enum names in `sensing-aware-tactical-standoff.md`; all three were fixed with dedicated production regression tests and a unit test mechanically pinning the spec's 36 disposition names to `tactical_targeting.py`.
- Editing a test file while a long `SimulationRuntimeFactory` pytest run was active triggered `PreparedScenario.assert_source_identity()` worktree-fingerprint protection—a good reminder to keep the worktree strictly frozen during production-factory test runs.
