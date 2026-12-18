# Development Phases - Block 21

**Phase range:** 141--142

**Status:** Complete (Phases 141 and 142 complete; `enable_scan_scheduling` re-enabled in Phase 141 as `REM-054a` with `enable_lod` honestly retained unsupported as `REM-054b`)

Block 21 owns future remediation of the two performance approximations that
failed the immutable Phase 118 v7 semantic study. Creating this roadmap does
not re-enable either control, reinterpret the terminal evidence, or start
Phase 141. Current production continues to reject positive scan-scheduling and
LOD inputs, plus non-default LOD tuning, until a later phase completes every
gate below. Block 21 also owns the separately measured Phase 118 transactional
FOW runtime regression; recording that performance deficit does not weaken the
integrity checks that exposed it or turn Phase 118 into a speed claim.

## Phase 141 - Performance-Approximation Re-enablement Integrity

Status: **Complete** (`REM-054a` closed for `enable_scan_scheduling` with strict schema-2 manifest `059b57d13b05c189961dbc357e8c7e8a2fb8d4fe1d926d483d1f81d148758434`; `enable_lod` honestly retained unsupported as `REM-054b`). See [Phase 141 postmortem](devlog/phase-141.md#postmortem).

Redesign native scan scheduling and sensing-only LOD only from a sourced model
contract. The terminal v7 evidence remains authoritative negative input: scan
scheduling passed 3/16 and failed 13/16, including a deterministic winner
reversal; Suwalki LOD passed 12/16 and failed 4/16 on the frozen covariance
budget. No later work may widen those budgets, delete observed pairs, tune
combat/catalog/scenario inputs, relabel provenance differences, or reuse any
burned v3--v7 seed for acceptance.

Before a fresh evidence plan is frozen, resolve or explicitly bound the
adjacent prerequisites exposed by Phase 118: tentative contact initiation and
aging, native-ready miss versus deferred-support semantics, sensing-aware
witness promotion, event-sequence alignment, and REM-044's sourced
sensor-specific covariance/provenance. Any proposal must distinguish a model
revision from an execution optimization and receive the applicable model,
determinism, data, scenario, convention, and design reviews.

Exit criteria: start from the current explicit-unsupported production red;
define one typed support policy across scenario YAML, API run/analysis,
runtime factory, manual contexts/managers, receipts, checkpoint capture and
restore, and public support exposure; freeze a new plan/schema identity with
fresh inputs disjoint from every diagnostic set; execute same-revision paired
production controls through `SimulationRuntimeFactory`; retain complete branch,
outcome, RNG, event, contact, targeting, checkpoint, and provenance evidence;
and obtain an accepted independently reload-verified artifact. Re-enablement
is forbidden until all of those gates, documentation audit, postmortem, and
the coherent Phase 141 commit pass.

## Phase 142 - Transactional FOW Runtime-Cost Integrity

Status: **Complete**. REM-055 (P1) is closed by the accepted implementation,
owner-approved bounded partial-recovery receipt, documentation audit, and
postmortem.

Reduce the production cost introduced by Phase 118's atomic FOW transaction
without removing its failure atomicity, owner-bound mutation detection,
canonical indexed-RNG transcript, deterministic parallel publication,
correlation-safe fusion, observer-support continuation, or strict receipt and
checkpoint reconciliation. The Phase 118 profile is the baseline signal: on
the same ten-tick `benchmark_battalion` workload, the phase-start median was
47.035449 seconds and the Phase 118 tree median was 59.220597 seconds, a
1.259063 ratio (+25.906%). The workload result was identical, but 81.60% of
the instrumented run-time delta was enclosed by the transactional FOW update.

Before implementation, freeze a reproducible production workload, hardware and
software context, warm-up/repetition policy, semantic identity projection,
memory measure, and an owner-approved gross-regression target. Profile the
overlapping deep-copy, canonical fingerprint, scan-count staging, fusion-batch,
indexed-RNG, spatial-query, and worker-lifecycle costs independently enough to
select a causal change rather than optimize a cumulative-profile artifact.

Exit criteria: retain exact production outcomes, ordered events, RNG authority,
failure atomicity, tamper rejection, checkpoint continuation, and public
receipts; demonstrate the selected optimization with matched before/after
timing and dispersion plus call and peak-memory profiles; pass the applicable
determinism, convention, scenario, slow, benchmark, and documentation gates;
and create one coherent Phase 142 commit. The pre-existing targeting loop may
be reported as the dominant absolute hotspot, but it must not be presented as
the cause of the Phase 118 regression without separate evidence.

The implementation now satisfies the behavioral and measurement portions of
that exit gate. The original `0.80` target was not met, and a formal `0.86`
run failed at `0.8635476449973133`. After explicit post-observation owner
approval of `0.87`, a fresh native-policy run passed with a median paired ratio
of `0.8611730824876394`, relative ranges of `0.013218477867904395` and
`0.016081253468878523`, and peak Python-allocation ratio of
`0.9504173671075903`. Exact outcomes, ordered events, receipts, conventional
and indexed RNG state, checkpoint bytes, and fresh-runtime continuation were
preserved. The exact 13,015-node revision-bound test union also passed with no
failures, errors, or skips. A final source-bound call profile also reduced
total calls from 518,194,574 to 473,385,421 and the non-additive transactional
FOW enclosure from 23.116448 to 9.683666 cumulative seconds; the phase devlog
records the raw artifact hashes and component comparison.

This is an accepted partial recovery on one declared production workload. It
does not satisfy the original `0.80` target, create a universal speed claim,
change sensor or targeting semantics, or re-enable scan scheduling or LOD.
See the [Phase 142 devlog](devlog/phase-142.md) for the threshold history,
evidence identities, validation, and limitations.
