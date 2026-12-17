# Phase 136 — Web UI Semantic Integrity

**Status: queued after Phase 135; REM-049 remains open.**

This log records preparatory web-UI and API boundary hardenings that improve
semantic fidelity without closing [REM-049](../remediation-backlog.md#rem-049-web-ui-replay-export-editor-and-analysis-semantics-are-incomplete).

## Landed preparatory work

- **Protected replay boundary & local pairing**: `api/replay_identity.py`,
  `api/routers/replay_auth.py`, `api/frame_read_access.py`,
  `api/replay_audit.py`, `api/replay_static.py`, and frontend
  `ReplaySessionBoundary` / `AuthorizedPositionMap` enforce verified operator
  and player-scoped frame authorization, private state/audit isolation, and
  explicit session expiry/revocation handling without eagerly fetching
  unscoped events or narrative on the Map tab.
- **Causal replay & cursor sync**: `frameInterpolation.ts` holds discrete unit
  status, arrivals, and detection state causally until the later capture tick;
  `useReplayCursor` shares `?tick=N` between time-series charts, embedded map,
  and fullscreen map; FOW view disables unscoped trails and engagement arcs.
- **Retained-event CSV & on-demand narrative export**: `retainedEventExport.ts`
  paginates all retained events cleanly with integrity checks on page count,
  offset, limit, and total; `RunDetailPage` fetches narratives on demand with
  route-change abort safety.
- **Terminal outcome & analysis evidence**: `terminalOutcome.ts`,
  `RunSummaryCard`, `PrintReportPage`, and `analysisEvidence.ts` distinguish
  right-censored `max_ticks` cutoffs from natural wins, preserve
  `effective_era` / `era_provenance` metadata, and enforce strict safe-integer
  and alpha/variant consistency across batch, compare, doctrine-compare, and
  sweep panels.
- **Catalog admission & editor preflight**: `api/meta_catalog.py`,
  `api/public_scenario_source.py`, `POST /api/scenarios/validate`, and
  `GET /api/meta/commanders?era=...` enforce public-catalog admission,
  era/clock preflight, and non-destructive draft preservation on refresh errors.

## Remaining work for REM-049

Full general-purpose editor authoring for era-qualified commander profiles,
doctrine/school wiring, and remaining UI semantic acceptance criteria remain
tracked under [REM-049](../remediation-backlog.md#rem-049-web-ui-replay-export-editor-and-analysis-semantics-are-incomplete).
