# Phase 121 — Production event time

**Status:** Complete; REM-034 closed.

The acceptance contract is [REM-034](../remediation-backlog.md#rem-034-production-combat-events-use-sentinel-timestamps).
For aggregate and auto-resolve events the context clock (or its immutable
per-call view) is the sole source of time. Read it before publishing or
mutating results. No clock mirror, feature flag, combat model change, RNG
change or checkpoint migration is required. Historical rows without a usable
instant must remain untimed; retrieval time is not simulation time.

At `8138889`, with only the pending tests and unrelated workflow cleanup,
`uv run --no-sync pytest -q tests/integration/runtime/test_event_time_integrity.py --tb=line`
failed both production cases: auto-resolve recorded `datetime.min` instead of
`2024-06-15T08:15:00Z`; aggregate resolution recorded it instead of
`1917-01-01T12:00:05Z`. Fresh-session restore and repeat-step assertions
precede the failing comparisons: repeatability alone did not detect this bug.

Production proof must cover event time, order, recorder continuation and
stored events/timeline exposure. Negative controls must reject an unusable
clock before exposed mutations. Closure also requires integrated tests,
independent review and the repository documentation and postmortem gates.

## Verification to date

The repair reads the context clock at both production auto-resolve branches
and passes the frozen context-clock view through each aggregate executor.
It changes event metadata, not damage, selections, resolution cadence,
draws, or the checkpoint format. The synthetic regressions use
`test_campaign_logistics` (seed 42) and the existing WW1 executor fixture
(seed 115); each waits at most four steps for nonempty matching events.
Each checks replay from before the triggering step as well as restore after it.

Independent review found that direct timeline generation could still print
legacy year-1 sentinels, although the HTTP projection correctly left them
undated. Adding the direct recorder regression first yielded three failures
(naive minimum, UTC minimum, and an ordinary naive timestamp). The formatter
and stored HTTP event model now share the same unknown-instant rule; recorder
history itself is not rewritten.

A byte-matched phase-only worktree at `8138889` (tracked patch SHA-256
`4c0b4b63c318c46c9135111e61ffbb30a3882324b856a37df9b22caaad676f06`;
new integration test SHA-256
`12beca1a747a0aef1f06d7e8196702f531bf42c0db319246c01871b1a1997fc2`)
passed the following focused selection, **123 passed, 0 skipped in 10.69 s**:

```bash
uv run --no-sync pytest -q --tb=short \
  tests/integration/runtime/test_event_time_integrity.py \
  tests/unit/simulation/test_auto_resolve.py \
  tests/unit/simulation/test_domain_resolution.py \
  tests/unit/tools/test_narrative.py \
  tests/unit/combat/test_fire_damage_regression.py \
  tests/benchmarks/test_benchmark_determinism.py::TestAutoResolvePRNGIsolation \
  tests/api/test_runs.py::test_stored_event_time_reaches_events_and_timeline \
  tests/api/test_openapi_frontend_contract.py \
  tests/api/test_analysis.py::test_tempo_endpoint
```

`uv run --no-sync python scripts/generate_openapi_types.py --check`,
`uv run --no-sync ruff check stochastic_warfare/ api/ tests/ scripts/`
and `git diff --check` passed on that snapshot. The HTTP test reads persisted
rows through real routes; it does not itself run the production simulation.
On the live checkout the integrated 120-case selection before the legacy fix
passed, but later two production cases correctly refused to run when dirty
provenance changed during capture. That refusal is not a passing test. The
detached snapshot avoids modifying the user's workflow cleanup or relaxing
provenance checks.

On unchanged frontend inputs, `npm run lint`, `npm test` (452/452 in 86
files), and `npm run build` passed, with React Router warnings and the Vite
chunk-size advisory. No throughput, historical fidelity, data, or calibration
claim is made.

The first audited API partition reported **343 passed, 2 failed**. Both failed
exact-response assertions omitted the newly declared timestamp. The production
field was kept; the oracles now require the scenario start plus the existing
logical event interval, in addition to all previously asserted fields. Both
specific tests passed in 6.15 s. The final integrated-checkout check also
passed 37/37 without skips (receipt `r_81efc0f8e79e91eb_4d07933ae9e71aeb8a36bce5`,
scope `/home/csmith/projects/stochastic-warfare`). It covered the two
synthetic runtime cases, direct narrative tests and three stored-event HTTP
tests. The two additional oracle changes are test-only; the new tracked patch
SHA-256 is `0a4bf7b0c6d1e524ccedf6b0c24e5f638048765f0c3f4e21f0c34049b8f3849e`.
The new integration test's hash is unchanged. The conditional closure
partitions must report terminal results for the correct snapshot. Neither
collection counts nor the earlier failed partition satisfy this gate.

On the new patch, catalog validation passed with zero errors and zero
warnings. The collection audit verified a pairwise-disjoint, exact union of
13,031 test IDs; this is not a pass count. The API partition passed 345/345
in 321.58 s and E2E passed 41/41 in 145.54 s. The equivalent isolated
dependency/policy profiles passed terrain 97/97 (`dev+terrain`, 3.71 s)
and benchmark-policy 129/129 (`dev`, 32.71 s). These overlapping profiles
are not additional partitions or throughput measurements. The owner checked
all four `result.json` records against JUnit: zero skips, errors or failures.
The manifest, JUnit, log and result for each selection are under
`artifacts/phase-121/gate-r3/` in separate directories.

Independent correctness review of the production snapshot found no open
findings after the legacy fix. A separate review of the last two HTTP test
changes confirmed all three timestamp expectations follow from the existing
start times and elapsed intervals, and no previous assertion was relaxed.

The frontend checks were also repeated on CI's Node 22 major in the isolated
profile checkout. The first launcher found no Node 22 executable and exited
before installation. With the platform distribution verified as `v22.23.5`,
`npm ci --no-audit --no-fund`, `npm run lint`, `npm test` (452/452 in 86
files) and `npm run build` passed. The chunk-size advisory remains.

The first standard run on gate-r3 **failed**: 12,401 passed, one failed,
six warnings. The source-local evidence validator rejected a stale
`test_evidence` annotation on the new runtime test. Its assertions already
provide a direct oracle; that annotation is for the validator's no-direct or
weak-oracle candidates, not a badge for strong tests. Removing only the
decorator kept both parameter cases and every assertion. On gate-r4,
the fresh-collection policy test and both real runtime cases passed together
(3 passed in 62.96 s). The tracked patch is unchanged; the new test SHA-256
is `bdc4419849b2f7b48a42d14092881acb6968320d6ec4c869dcea64588cccef27`.
A fresh collection and ordinary partition execution followed on that
revision; the focused result alone did not supersede the failed partition.

## Postmortem

**Verdict: accept REM-034.** On the frozen phase-only candidate the triggering
clock reaches aggregate engagement/damage and auto-resolve destruction.
The direct helper rejects unusable time before mutating its results. The
production tests assert nonempty event types, exact instants and order, and
fresh checkpoint continuation. Events reach the database through the normal
recorder serializer. Stored HTTP events and both timeline projections expose
known instants without inventing absent legacy time. There is no separate
enabled/disabled mode. Review found no remaining correctness or wiring blocker.

The final ordinary partition receipts were checked against the JUnit cases
and the revision-bound collection manifest (SHA-256
`21faec042a4bf592cd3cd600d7eca1c5afd37ba890df956aeac1732ae9c81109`):

| Partition | Passed | Failures/errors/skips | Warnings | Wall time |
|---|---:|---:|---:|---:|
| standard | 12,402 | 0 | 6 | 1,612.86 s |
| api | 345 | 0 | 0 | 322.74 s |
| e2e | 41 | 0 | 0 | 149.87 s |

The warnings concerned a deprecated UTC helper and Matplotlib rendering in
unrelated tests. Exact commands, run from the phase-only snapshot with its own
locked environment (`G` is the absolute `artifacts/phase-121/gate-r4` path):

```bash
uv run --no-sync python scripts/validate_test_partitions.py --output "$G/audit.json"
for p in standard api e2e; do
  uv run --no-sync python scripts/run_pytest_partition.py "$p" \
    --audit-manifest "$G/audit.json" --manifest "$G/$p/manifest.json" \
    --junit "$G/$p/junit.xml" --forbid-skips --timeout-seconds 2700
done
```

**Scope and limits.** The final gate covered 12,788 executed ordinary tests;
13,031 was the collection total, **not** an executed-suite count. Terrain,
benchmark-policy and Node 22 frontend checks are recorded separately above.
Extended slow/benchmark partitions, historical studies, calibration and
speed measurements were not run for this metadata-only change. No weapon,
scenario or model parameter changed. Hosted image CI was not run or claimed.
Strict MkDocs, fragment controls and the compact-navigation test verify the
current pages, including the phase log linked from the history index.
The later test-efficiency cleanup has its own proof and is not in this phase.
