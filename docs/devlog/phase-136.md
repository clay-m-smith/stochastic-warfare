# Phase 136 — Web UI Semantic Integrity

**Status: Implementation and verification complete (`REM-049` ready to close at landing).**

## Contract & Scope

Phase 136 closes
[REM-049](../remediation-backlog.md#rem-049-web-ui-replay-export-editor-and-analysis-semantics-are-incomplete)
from [Block 19](../development-phases-block19.md#phase-136-web-ui-semantic-integrity)
starting from clean HEAD `ea2dfbe` (which already includes Phase 127 `REM-040`,
Phase 128 `REM-041` player-safe replay auth & `AuthorizedPositionMap`, and
Phase 137 `REM-050` strict `EscalationLadderConfig` / `DEWConfig` schemas).

### Landed preparatory work

Before Phase 136 execution, preparatory hardenings landed on `main`:

- **Protected replay boundary & local pairing**: `api/replay_identity.py`,
  `api/routers/replay_auth.py`, `api/frame_read_access.py`,
  `api/replay_audit.py`, `api/replay_static.py`, `ReplaySessionBoundary`, and
  `AuthorizedPositionMap` (Phase 128 / `REM-041`).
- **Causal interpolation & shared cursor primitives**: `frameInterpolation.ts`
  (causal discrete hold for status, arrivals, and detection), `useReplayCursor`
  (`?tick=N` URL/tab synchronization), and FOW withholding of unscoped trails
  and arcs.
- **Paginated CSV & on-demand narrative foundations**: `retainedEventExport.ts`
  (offset/page/total validation) and abort-safe on-demand narrative download in
  `RunDetailPage.tsx`.
- **Terminal outcome & client semantic validators**: `terminalOutcome.ts`,
  `RunSummaryCard.tsx`, `PrintReportPage.tsx`, and `analysisEvidence.ts`.
- **Catalog admission & era-qualified commander API**: `api/meta_catalog.py`,
  `api/public_scenario_source.py`, `POST /api/scenarios/validate`, and
  `GET /api/meta/commanders?era=...`.

### Phase 136 Delivery

1. **Replay cursor, causal overlays, dynamic sidebar, and shortcut affordances**:
   - Connected the shared `?tick=N` cursor cleanly across time-series charts,
     embedded `MapTab.tsx` (with a styled **Fullscreen map** link preserving
     `?tick=N`), and `FullscreenMapPage.tsx` (with keyboard shortcut hint).
   - Tightened `TacticalMap.tsx` engagement arc causality to strictly
     `arc.tick <= tick && tick - arc.tick < fadeWindow` (zero future-event
     leakage) and filtered movement trails strictly to currently visible units
     (respecting the **Destroyed** toggle).
   - Verified selected-unit sidebar updates dynamically from the active replay
     frame and clears cleanly when filtered out or hidden.
   - Wired `?` keyboard shortcut and a `Shortcuts (?)` toolbar button
     (`MapControls.tsx`) opening `KeyboardShortcutHelp.tsx` (fixing Headless UI
     v2 reopen behavior and dark-mode styling) across both `TacticalMap.tsx`
     (operator) and `AuthorizedPositionMap.tsx` (player `SIDE_FOW`).
2. **Complete multi-page retained event CSV export**:
   - Hardened `frontend/src/lib/retainedEventExport.ts` with per-row schema
     validation inside every page so malformed rows fail explicitly instead of
     emitting `undefined` cells.
   - Proved multi-page complete export above the `10,000`-row page boundary on
     both sides: backend archive pagination (`10,005` rows across 2 pages in
     `tests/api/test_retained_archive_reads.py`) and frontend CSV generation +
     count receipt (`10,003` rows across 2 pages in
     `frontend/src/__tests__/pages/RunDetailPage.export.test.tsx`).
3. **Catalog-backed Space configuration endpoint & editor**:
   - Added read-only `GET /api/meta/space-catalog` (`api/routers/meta.py`,
     `api/schemas.py`, synced `frontend/src/types/openapi.generated.ts`) backed
     by strict public-catalog admission (`require_public_catalog_path`,
     single-link regular-file reads, unique-key YAML, `ConstellationDefinition`
     / `ASATWeaponDefinition` validation), exposing side ownership, altitude
     envelopes, `supports_imint_fusion`, deterministic `satellite_ids`, and
     `production_supported` (failing closed with HTTP 503 on catalog/admission
     errors).
   - Built `frontend/src/pages/editor/SpaceConfigEditor.tsx` enforcing era
     (`disabled_modules` excluding `space`) and scenario-side ownership checks
     before enabling `space_config`, atomic `calibration_overrides.enable_space_effects=true`
     binding for eligible IMINT fusion toggles, and production-supported KKV
     ASAT scheduling against reachable opposing satellites (with clean ASAT
     clear and orphan-asset pruning).
4. **Era-aware `CommanderPicker.tsx`**:
   - Replaced the 15-line stub with a full per-side selector wired to
     `GET /api/meta/commanders?era=...`, validating all-or-none side profiles,
     flagging era-incompatible profiles after an era switch (with atomic
     **Clear all commander profiles** recovery), alerting on `requires_school`
     prerequisites with one-click `school_config` enablement, and preserving
     authored drafts on catalog refresh errors.
5. **Production-owned `DoctrinePicker.tsx`**:
   - Replaced the 14-line stub with an exact-unit selector wired to
     `GET /api/meta/schools` and deterministic planned unit ID derivation
     (`frontend/src/lib/plannedUnitIds.ts`, matching `RuntimeForceBuilder`
     initial `{side}_{unit_type}_{idx:04d}` and `ScenarioLoader` arriving
     `reinforce_{side}_{wave:04d}_{unit_type}_{idx:04d}` IDs).
   - Writes exclusively canonical `school_config.unit_assignments` (zero legacy
     `side_defaults` or `{side}_school` proxy keys), supports side-wide exact
     assignment (**Apply to all `<side>` units**), and flags stale unit IDs or
     legacy/unknown keys.
6. **Strict Escalation & DEW editor controls**:
   - Built `frontend/src/pages/editor/EscalationDewEditor.tsx` and updated
     `frontend/src/lib/editorConfigCapabilities.ts` to align strictly with
     Phase 137's `EscalationLadderConfig` (`cooldown_s`, `hysteresis_factor`,
     `desperation_weights` sum-to-1 check, 11-entry monotonic `entry_thresholds`)
     and `DEWConfig` (all 10 typed fields), emitting zero retired `enable_*` or
     dead keys and offering one-click removal for legacy imported drafts.
7. **End-to-end Analysis provenance & input binding**:
   - Bound `scenario`, `overrides_a`, and `overrides_b` (sparse JSON dicts) into
     `POST /api/analysis/compare` responses and `scenario` into
     `POST /api/analysis/sweep` responses (`api/routers/analysis.py`).
   - Hardened `frontend/src/utils/analysisEvidence.ts` with canonical sorted-key
     JSON verification and object-shape validation on returned overrides and
     scenario identifiers.
   - Bound every fixed and selectable input (`overrides_a`/`overrides_b`,
     `parameter_name`/`values`, fixed `base_seed=42`, fixed `alpha=0.05`, fixed
     empty Doctrine Compare calibration patch) across pre/post `AnalysisSettings`
     cards and surfaced complete worktree SHA-256, data/catalog/doctrine-catalog,
     doctrine-assignment, and initial/final loadout digests in
     `ComparisonCharts.tsx`, `ComparePanel.tsx`, `SweepPanel.tsx`, and
     `DoctrineComparePanel.tsx`.
8. **Documentation synchronization**:
   - Updated `docs/guide/web-ui.md` (complete CSV export, full editor subsystem
     guides, fullscreen map link, causal overlays & dynamic sidebar, synced
     Phase 128 `SIDE_FOW` + operator FOW boundaries, keyboard shortcut modal,
     and analysis input/provenance bindings) and `docs/reference/api.md`
     (`GET /api/meta/space-catalog`, compare/sweep response bindings).

## Completion Evidence Matrix

| Capability | D | L | W | E | X | O | P | Primary Verification Locators |
|---|---|---|---|---|---|---|---|---|
| Replay cursor, causal overlays, dynamic sidebar & shortcut affordances | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `frontend/src/components/map/TacticalMap.tsx`, `AuthorizedPositionMap.tsx`, `MapControls.tsx`, `KeyboardShortcutHelp.tsx`, `pages/runs/tabs/MapTab.tsx`, `pages/map/FullscreenMapPage.tsx`; `TacticalMap.test.tsx`, `MapTab.test.tsx`, `frameInterpolation.causality.test.ts`, `TickSync.test.tsx`, `AuthorizedSideOverlays.test.tsx`, `ReplaySessionBoundary.test.tsx` |
| Complete multi-page retained event CSV export | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `frontend/src/lib/retainedEventExport.ts`, `pages/runs/RunDetailPage.tsx`; `tests/api/test_retained_archive_reads.py::test_multipage_retained_events_over_page_boundary_export_exact_order_and_count` (`10,005` rows across 2 pages), `RunDetailPage.export.test.tsx` (`10,003` rows across 2 pages), `retainedEventExport.test.ts` |
| Space catalog API & catalog-backed Space editor | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `api/routers/meta.py` (`GET /api/meta/space-catalog`), `api/schemas.py`, `frontend/src/types/openapi.generated.ts`, `frontend/src/pages/editor/SpaceConfigEditor.tsx`; `tests/api/test_meta.py`, `tests/api/test_meta_catalog.py::test_space_catalog_enforces_public_admission_and_fails_closed`, `tests/api/test_scenario_editor.py::test_editor_space_config_uses_catalog_ids_and_passes_production_loader`, `tests/api/test_openapi_frontend_contract.py`, `ConfigToggles.test.tsx` |
| Era-aware CommanderPicker & production-owned DoctrinePicker | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `frontend/src/pages/editor/CommanderPicker.tsx`, `DoctrinePicker.tsx`, `lib/plannedUnitIds.ts`, `hooks/useScenarioEditor.ts`; `tests/api/test_scenario_editor.py::test_editor_era_commanders_and_initial_plus_arriving_schools_provenance` (initial + arriving provenance via `POST /api/runs/from-config`), `CommanderPicker.test.tsx`, `DoctrinePicker.test.tsx`, `plannedUnitIds.test.ts` |
| Strict Escalation & DEW editor schema alignment | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `frontend/src/pages/editor/EscalationDewEditor.tsx`, `lib/editorConfigCapabilities.ts`; `tests/api/test_scenario_editor.py`, `tests/api/test_ignored_enable_markers.py`, `ConfigToggles.test.tsx` |
| Analysis request/result provenance binding | **Yes** | **Yes** | **Yes** | **N/A** | **Yes** | **Yes** | **Yes** | `api/routers/analysis.py`, `frontend/src/utils/analysisEvidence.ts`, `frontend/src/pages/analysis/{ComparePanel,SweepPanel,DoctrineComparePanel,BatchPanel}.tsx`, `components/charts/ComparisonCharts.tsx`; `tests/api/test_analysis.py`, `ComparePanel.test.tsx`, `SweepPanel.test.tsx`, `DoctrineComparePanel.test.tsx`, `BatchPanel.test.tsx` |

*`E` (checkpoint/continuation) rationale*: **`N/A`** across Phase 136 because this
phase modifies only the API read/analysis presentation layer, OpenAPI transport
types, React frontend, and user documentation — zero core `stochastic_warfare/*`
engine, RNG, or checkpoint state code was changed. Existing checkpoint and
replay authorization contracts remain untouched and verified.

## Review Gates

- **`$simplify` & verifier audit**: Reviewed the full diff across all touched
  backend and frontend files. Extracted shared `_load_models` helper in
  `api/routers/meta.py` and `readSchoolAssignments` in
  `frontend/src/hooks/useScenarioEditor.ts`; fixed a real bug where clicking
  **Clear ASAT orders** in `SpaceConfigEditor.tsx` spread `parsed.raw` over the
  deleted keys (added a regression assertion in `ConfigToggles.test.tsx`),
  fixed duplicate ASAT ordinal generation and orphaned ASAT asset pruning,
  reflected `checked={selectedSet.has(c.constellation_id)}` on incompatible
  constellations (with uncheck recovery and exclusion from ASAT target lists),
  eliminated stale `entry_thresholds` draft state and blank-token `Number('') -> 0`
  coercion in `EscalationDewEditor.tsx`, made `scenario`/`overrides_a`/`overrides_b`
  required and fail-closed on `CompareResult`/`SweepResult` without silent
  fallback in `ComparePanel.tsx`/`SweepPanel.tsx`, added an end-to-end valid KKV
  ASAT schedule roundtrip test through `POST /api/scenarios/validate` and
  `POST /api/runs/from-config` in `tests/api/test_scenario_editor.py`, and added
  defensive catalog response shape guards in `DoctrinePicker.tsx`,
  `CommanderPicker.tsx`, and `SpaceConfigEditor.tsx`.
- **`$cross-doc-audit`**: Audited `docs/guide/web-ui.md` end-to-end and
  `docs/reference/api.md` against the current codebase, replacing stale pre-Phase
  128/136/137 statements (10,000-row CSV caveat, missing fullscreen map link,
  future-arc window caveat, pre-Phase 128 FOW/auth text, missing keyboard
  shortcut modal, disabled School/Space/Commander editor prose, and analysis
  provenance summaries).

## Verification Results

All commands run cleanly on the final Phase 136 working tree (branched from
`ea2dfbe`, with zero concurrent edits during execution):

| Check | Command | Result |
|---|---|---|
| Frontend unit & component tests | `npm --prefix frontend test -- --run` | **101 files / 698 tests passed** (0 failed) |
| Frontend lint | `npm --prefix frontend run lint` | **exit 0** (`eslint src/`) |
| Frontend TypeScript + production bundle | `npm --prefix frontend run build` | **exit 0** (`tsc -b && vite build`, 439 modules) |
| Targeted API + OpenAPI + replay + editor + analysis tests | `uv run --no-sync pytest tests/api/test_meta.py tests/api/test_meta_catalog.py tests/api/test_scenario_editor.py tests/api/test_editor_era_preflight.py tests/api/test_ignored_enable_markers.py tests/api/test_retained_archive_reads.py tests/api/test_analysis.py tests/api/test_openapi_frontend_contract.py tests/api/test_replay_authorization_production.py -q --tb=short` (and re-run of 5 updated suites: `75 passed`) | **111 passed** (0 failed, 0 skipped; verifier also verified full `tests/api/`: 497/497) |
| Python static lint (`ruff`) | `uv run --no-sync ruff check api/ tests/api/` | **All checks passed!** (exit 0) |
| OpenAPI frontend transport check | `uv run --no-sync python scripts/generate_openapi_types.py --check` | **exit 0** (current) |
| Test evidence audit | `uv run --no-sync python scripts/validate_test_evidence.py` | **exit 0** (587 annotated definitions, 157 `behavioral_oracle`, 376 `structural_only`) |
| Docs link validation | `uv run --no-sync python scripts/validate_docs_links.py` | **exit 0** (`invalid_diagnostic: true`, `valid_exit_code: 0`) |
| Strict docs build | `uv run --no-sync mkdocs build --strict --site-dir /tmp/sw-rem049-docs-site` | **exit 0** |
| Patch hygiene | `git diff --check` | **exit 0** |

### Exclusions & Residual Limitations

- **Unrun partitions**: Full repository non-API partitions (`standard`, `e2e`,
  `slow-only`, `benchmark-only`, `slow-benchmark`), `terrain`, `benchmark-policy`,
  and `scripts/validate_scenario_data.py` were not run because zero core
  `stochastic_warfare/*` or `data/*` files were modified.
- **Direct API submission of side-mismatched Space constellation**:
  `SpaceCatalog.resolve` (`stochastic_warfare/space/catalog.py`, outside Phase
  136 file ownership) raises plain `ValueError` rather than
  `ScenarioReferenceError` when a constellation belongs to a side absent from
  the scenario; `api/runtime_errors.py` (`RUNTIME_INPUT_EXCEPTIONS`, also
  outside Phase 136 file ownership) does not map bare `ValueError` to HTTP 422
  on direct `POST /api/runs/from-config` requests. The web UI prevents
  selecting incompatible constellations before submission, and
  `SpaceCatalog.resolve` rejects them fail-closed at runtime.

## Postmortem

- **What went well**: Building on Wave 0's `useReplayCursor`, causal
  `frameInterpolation.ts`, `retainedEventExport.ts`, `analysisEvidence.ts`,
  Phase 128's `AuthorizedPositionMap`, and Phase 137's strict Escalation/DEW
  models allowed Phase 136 to deliver complete, production-backed UI authoring
  and replay semantics without touching core simulation code.
- **Defects caught before completion**:
  1. `KeyboardShortcutHelp.tsx` failed to reopen on a second toggle under
     Headless UI v2 in jsdom until guarded with `if (!open) return null`.
  2. `SpaceConfigEditor.tsx`'s initial `Clear ASAT orders` handler spread
     `parsed.raw` before applying deletions, silently restoring ASAT fields;
     caught during the `$simplify` pass and covered by a regression test.
  3. Existing accessibility test `forms.test.tsx` mocked `fetch` with a
     non-array scenario object for all unmatched URLs; defensive catalog shape
     guards in `DoctrinePicker.tsx`, `CommanderPicker.tsx`, and
     `SpaceConfigEditor.tsx` kept existing tests green without weakening
     production validation.
  4. `test_analysis.py` enforces git worktree stability during dirty-worktree
     provenance checks; running verification only after edits settle guarantees
     reproducible provenance attribution.
- **Follow-up items**:
  - Mapping `SpaceCatalog.resolve` side-ownership / unknown-constellation
    errors onto `ScenarioReferenceError` (or a dedicated typed exception in
    `RUNTIME_INPUT_EXCEPTIONS`) so direct non-UI `POST /api/runs/from-config`
    clients receive HTTP 422 rather than a failed task status.
  - Shared registry closure updates at landing: mark `REM-049` **Closed** in
    `docs/remediation-backlog.md` (`D=Yes, L=Yes, W=Yes, E=N/A, X=Yes, O=Yes, P=Yes`,
    linking `devlog/phase-136.md#postmortem`), mark Phase 136 complete in
    `docs/development-phases-block19.md`, and update `docs/devlog/index.md` if
    needed.
