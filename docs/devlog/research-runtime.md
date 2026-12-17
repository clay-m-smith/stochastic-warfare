# Research runtime integration

This cross-cutting engineering work builds on the `7714362` baseline and is
not a numbered phase closure. The [roadmap](../product-roadmap.md) defines
acceptance and the [contract](../specs/research-spine.md) defines the public
interfaces.

- **Repository.** The three backlog views link to the original ranked ledger.
  Concurrent checks exposed a race in dirty-revision measurement whenever a
  concurrent build or edit modified Git-visible files; run isolated builds and
  test partitions without modifying the working tree mid-run rather than
  disabling source-identity checks.
- **Run boundaries.** A `max_ticks` cutoff is right-censored and distinct from
  a natural terminal result. Six short CLI and HTTP transport cases in
  `tests/e2e/test_research_spine.py` verify CLI/HTTP parity, persistence,
  reopen, and authorized replay. Generic script completion is checkpointed by
  declaration ordinal and canonical schedule digest; a checkpoint taken on a
  deadline contains the terminal stop itself. A late restore failure without a
  shared transaction latches that session closed; a preflight rejection leaves
  the live session usable.
- **Ownership.** Format 119 binds checkpoints to the resolved runtime
  `catalog_revision` (including unused supply items) with an explicit
  `legacy_catalog_revision` sidecar for trusted format-118 migration.
  `StockpileManager` checks representable transfer rounding and rolls back
  both donor and recipient on failure before publishing delivery events.
  `MaintenanceEngine` validates exact owner/equipment key alignment and stages
  restore atomically; `MedicalEngine` stages restore atomically and releases
  facility capacity before publishing completion events. Coexisting sessions
  have separate clocks, seeds, and recorders.
- **Diagnostics.** `scripts/evaluate_scenarios.py` now checks the initial
  `TickResolution` enum directly for `started_tactical` and inspects the
  runtime execution receipt for `reached_tactical` instead of stringifying the
  enum or inferring resolution from event names.
- **Analysis.** `ResearchController` enforces single-owner advance, checkpoint,
  and halt semantics. `run_monte_carlo` reconciles every requested seed with
  conditional Wilson 95% intervals and finite-request bounds. `study_design`
  inspects study plans without executing simulations. Legacy `max_ticks` batch
  vectors encoding a provisional leader as `win_<leader>=1.0` are explicitly
  rejected as unsupported without silently rewriting stored rows.

## Evidence and limits

The [original study](phase-117.md) still failed: none of the 20 runs met
all gates. Each reached the 276-tick cap at 1,380 seconds, before the
1,800-second horizon, with no natural termination observed. The separate
one-tick roster control observed five active entries. Neither result is
eligible for promotion. The historical performance study was not rerun or
re-tuned.

The existing ranked issue records continue to govern all 23 open/queued items,
including REM-016, REM-020, REM-021, REM-035, REM-038, REM-039, REM-040,
REM-041, REM-045, REM-047, REM-048, REM-049, and REM-050. No new historical
evidence acceptance follows from software regression tests.
