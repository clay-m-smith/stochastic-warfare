# Phase 128 - Player-Safe Targeting Exposure Authorization

**Status:** Complete (pending coordinator shared-registry updates at landing)

**Remediation:** [REM-041](../remediation-backlog.md#rem-041-player-facing-targeting-exposure-lacks-caller-authorization)

**Start Revision:** `4f47565` (building on preparatory Wave 0 commit `c759ff6`)

## Objective and Contract

Close [REM-041](../remediation-backlog.md#rem-041-player-facing-targeting-exposure-lacks-caller-authorization) and [Block 14 Phase 128](../development-phases-block14.md#phase-128-player-safe-targeting-exposure-authorization) by enforcing server-owned caller authorization for stored replay frame reads, guaranteeing side-safe defaults and zero cross-side/target/attachment/roster leakage before archive access, persisting verifiable authorization audit decisions, feeding the authorized `SIDE_FOW` projection into every map overlay and interaction, and proving the entire boundary on real production `SimulationRuntimeFactory` / `SimulationEngine` runs.

### Non-Goals and Preserved Boundaries

- No core simulation files under `stochastic_warfare/` were modified; Phase 115/118 paired frame capture and atomic decoding remain the authoritative storage contract.
- Unscoped endpoints outside `/api/runs/{id}/frames` (such as `/api/runs/{id}/events`, `/api/runs/{id}/terrain`, and run summaries) are never fetched by player replay sessions and remain separately tracked where applicable under [REM-049](../remediation-backlog.md#rem-049-web-ui-replay-export-editor-and-analysis-semantics-are-incomplete).
- Shared registry files (`docs/remediation-backlog.md`, `docs/development-phases-block14.md`, `docs/devlog/index.md`, `mkdocs.yml`, `data/validation/historical_claims.yaml`) were left untouched per Wave 1 file-ownership boundaries; exact landing updates are supplied in the handoff.

## Preparatory Baseline vs Phase 128 Implementation

Wave 0 (`c759ff6`) established server-side replay identity (`api/replay_identity.py`), same-origin pairing sessions (`api/routers/replay_auth.py`), grant verification (`api/frame_read_access.py`), seven-day private decision auditing (`api/replay_audit.py`), access-log privacy (`api/replay_access_log_privacy.py`), static isolation (`api/replay_static.py`), and the frontend `ReplaySessionBoundary` / `ReplayMapAccess` session gate, leaving player map rendering as a minimal dot list without interactive overlays and leaving production-run authorization/audit/legacy proof incomplete.

Phase 128 closes the remaining gaps:

1. **Strict Frontend Transport Scope Validation (`frontend/src/api/map.ts`)**:
   - Rejects `SIDE_FOW` responses containing privileged `targeting`/`targeting_outcomes`, cross-side `tracks` (`reporting_side !== viewer_side`), duplicate `track_id`s, cross-side `side_targeting`/`side_targeting_outcomes`, dangling `target_track_id` references absent from `frame.tracks`, or forbidden ground-truth/attachment keys (`target_id`, `weapon_id`, `ammunition_id`, `observer_track_support`, `source_equipment_index`, `covariance`, sensor IDs/roles).
   - Rejects `PRIVILEGED_ENGINE` responses containing non-empty `SIDE_FOW` arrays.
2. **Pure Authorized Side-Projection Layer (`frontend/src/lib/sideFowProjection.ts`)**:
   - Derives viewport extent, visible own units, visible opaque `SideFowPublicTrack` contacts, causal movement trails (own units + visible opaque tracks over prior frames only), causal side-authorized engagement/targeting arcs (from `side_targeting_outcomes` and `side_targeting` joined to visible own shooters and visible opaque tracks — zero unscoped `/events`), hit testing, and opaque track rendering exclusively within `viewer_side`.
3. **Full Authorized Side-Projection Map Overlays & Interactions (`frontend/src/components/map/AuthorizedPositionMap.tsx`, `TrackDetailSidebar.tsx`, `UnitDetailSidebar.tsx`, `MapControls.tsx`, `MapLegend.tsx`)**:
   - Upgrades the player `SIDE_FOW` replay view to a full interactive tactical canvas with main own markers, opaque contact diamonds + uncertainty rings, causal movement trails, causal targeting/revalidation engagement arcs, hit testing for own units and opaque tracks, `UnitDetailSidebar` (with `SIDE_FOW` targeting summary) and `TrackDetailSidebar` (strictly public `SideFowPublicTrack` fields), own-only sensor range circles (never drawn for opaque tracks), own-only `MapLegend`, and a server-enforced `SIDE_FOW: <side>` badge with no client-side FOW bypass or unauthorized side selector.
   - Scopes selection to `(runId, viewerSide)` and clears withdrawn unit/track selections immediately on frame advance, filter toggle, run change, or side switch without resurrecting them if they later reappear.
4. **Operator Local-FOW Preview Hardening (`frontend/src/components/map/TacticalMap.tsx`)**:
   - Prevents sensor range circles from rendering for non-`fowSide` units when local FOW preview is active, restricts `MapLegend` to currently visible sides under FOW (never disclosing undetected sides), and clears selected state immediately on `fowSide` changes while preserving withheld unscoped trails and engagement arcs.
5. **Production-Path Backend & Frontend Behavioral Proof**:
   - `tests/api/test_replay_authorization_production.py` executes real `SimulationRuntimeFactory` / `SimulationEngine` FOW and non-FOW runs via `POST /api/runs/from-config`, provisions host-CLI operator and player accounts/grants (`pair`, `pair-player`, `grant`, `revoke-grant`, `revoke-all`), proves SQLite zero-read enforcement before denial on 401/403 (unauthenticated, cross-side, privilege-escalating, ambiguous multi-side, channel smuggling), proves implicit single-side `SIDE_FOW` derivation (including mixed evaluator grants), verifies zero ground-truth/attachment/roster leakage, proves legacy/no-FOW fail-closed behavior without side synthesis, verifies restart persistence and revocation, and reconciles every `allow`/`deny` entry in the host-private audit log (`python -m api.replay_audit show`).
   - `frontend/src/__tests__/components/map/AuthorizedSideOverlays.test.tsx`, `frontend/src/__tests__/api/frameScopeContract.test.ts`, and `frontend/src/__tests__/pages/ReplayFrameErrors.test.tsx` prove every overlay, hit-test, sidebar, sensor-circle, scope-leak rejection, and frame/side selection-clearing invariant.
6. **Documentation Synchronization (`docs/reference/api.md`)**:
   - Removed stale claims that `PRIVILEGED_ENGINE` is the omitted-query default and that caller authorization remained unimplemented; documented the exact pairing, grant, narrowing, denial, audit, legacy, and frontend overlay contracts.

## Completion Evidence Matrix

| Stage | Status | Behavioral Evidence |
|---|---|---|
| **Declared** | Yes | Typed server authorization models (`FrameReadGrant`, `VerifiedFrameReader`, `FrameReadDenial` in `api/frame_read_access.py`), identity/session schemas (`PairRequest`, `SignedIn`, `SignedOut` in `api/routers/replay_auth.py`), strict OpenAPI transport types (`frontend/src/types/openapi.generated.ts`, verified by `scripts/generate_openapi_types.py --check`), and fail-closed frontend frame validator (`frontend/src/api/map.ts`, proven by `frameScopeContract.test.ts`). |
| **Loaded** | Yes | Stock local app loads `ReplayIdentity` and `ReplayAudit` from private POSIX directories (`api/private_replay_state.py`, `api/main.py`) with startup static-layout isolation (`api/replay_static.py`); custom apps bind `frame_read_authority` without local fallback (`test_stock_replay_pairing.py`, `test_private_replay_layout.py`). |
| **Wired** | Yes | `GET /api/runs/{id}/frames` executes `authorize_frame_read` and commits `record_frame_decision` strictly before `get_db(request).get_run(run_id)` (`api/routers/runs.py`); frontend map routes mount exclusively below `ReplaySessionBoundary` and `ReplayMapAccess`, routing players to `SideMapFrames` -> `AuthorizedPositionMap` with zero `/terrain` or `/events` fetches (`ReplayFrameErrors.test.tsx`). |
| **Enabled** | Yes | Stock pairing/cookie path and custom `FrameReadAuthority` path are both active by default with zero unauthenticated or silent-privilege bypass; disabled/unprovisioned/unauthenticated/revoked/unsafe-channel controls all fail closed 401/403 (`test_frame_read_authority.py`, `test_local_replay_identity.py`, `test_replay_authorization_production.py`). |
| **Exercised** | Yes | Real production `SimulationRuntimeFactory` / `SimulationEngine` FOW and non-FOW runs submitted via `POST /api/runs/from-config`, persisted in SQLite, and queried across unauthenticated, single-side player, multi-side player, cross-side player, absent-side player, ungranted player, operator, and mixed evaluator callers (`test_replay_authorization_production.py`); frontend overlays exercised across markers, opaque tracks, trails, arcs, hit testing, sidebars, and sensor circles (`AuthorizedSideOverlays.test.tsx`). |
| **Outcome-affecting** | Yes | Observable HTTP 200 vs 401/403/409/422/503 distinctions with SQLite trace proving zero archive reads on denial, exact payload isolation with zero leaked target/enemy/attachment/roster strings, exact `allow`/`deny` host audit log parity, and observable canvas/DOM overlay, sidebar, sensor-circle, and selection-clearing transitions (`test_replay_authorization_production.py`, `AuthorizedSideOverlays.test.tsx`, `WithheldReplayLayers.test.tsx`, `ReplaySelectionPrivacy.test.tsx`). |
| **Persisted/exposed** | Yes | Credentials, side grants, and seven-day decision audit persist across `create_app` restarts in `0o700`/`0o600` private SQLite stores, survive/enforce `revoke-grant` and `revoke-all`, suppress Uvicorn access-log leaks, send `Cache-Control: no-store`, handle legacy pre-118 paired and bare/no-FOW stored frames fail-closed without side synthesis, and expose strictly side-scoped overlays in the React UI (`test_replay_authorization_production.py`, `test_frame_access_audit.py`, `test_replay_audit.py`, `test_replay_access_log_privacy.py`). |

Note on conditional Phase Skill Routes (`CODEX.md`): `$validate-conventions`, `$audit-determinism`, `$validate-data`, `$evaluate-scenarios`, `$profile`, `$research-military`, and `$research-models` are `N/A` because Phase 128 modifies no files under `stochastic_warfare/` or `data/` and introduces no stochastic, military-model, or simulation-tick behavior changes.

## Simplify Review (`$simplify`)

Reviewed full Phase 128 diff (`4f47565..HEAD`):

- **Finding 1 (MEDIUM — `frontend/src/components/map/AuthorizedPositionMap.tsx`)**: Selection state and viewport auto-fit initially keyed only on `viewerSide`, allowing potential selection carryover if `runId` changed while `viewerSide` stayed equal. **Fix applied**: scoped `AuthorizedSelection` and `fittedKeyRef` to `(runId, viewerSide)`.
- **Finding 2 (LOW — `frontend/src/components/map/AuthorizedPositionMap.tsx`)**: `mapShortcuts` `useMemo` depended on the whole `playback` object returned by `usePlayback`, which re-registers keyboard listeners on frame updates. **Fix applied**: destructured `{ isPlaying, play, pause, stepForward, stepBackward, setSpeed }` to match `TacticalMap.tsx`.
- **Intentional Separation Preserved**: Kept `AuthorizedPositionMap` (typed strictly to `SideFowFramesData`, zero terrain/event props) decoupled from privileged `TacticalMap` so TypeScript enforces the visibility boundary at compile time.

**Simplify Verdict:** `READY AFTER IN-SCOPE FIXES`.

## Cross-Doc Audit (`$cross-doc-audit`)

| Area | Verdict | Notes |
|---|---|---|
| 1. Roadmap & devlog alignment | PASS (pending landing) | `docs/devlog/phase-128.md` aligns with Block 14 Phase 128 criteria; shared `docs/development-phases-block14.md` and `docs/devlog/index.md` updates are supplied for coordinator landing. |
| 2. Remediation traceability | PASS (pending landing) | Every REM-041 bullet maps to verified behavioral tests; `docs/remediation-backlog.md` closure update supplied for coordinator landing. |
| 3. Contract accuracy | PASS | `docs/reference/api.md` matches `api/frame_read_access.py`, `api/replay_identity.py`, `api/replay_audit.py`, `api/routers/replay_auth.py`, `api/routers/runs.py`, and `frontend/src/api/map.ts`. |
| 4. Production evidence | PASS | Every `D/L/W/E/X/O/P` stage has fresh production-path behavioral evidence. |
| 5. Architecture accuracy | PASS | No core simulation dependency or ownership drift. |
| 6. API accuracy | PASS | OpenAPI generation check (`scripts/generate_openapi_types.py --check`) and `test_openapi_frontend_contract.py` pass with zero drift. |
| 7. Data & catalog accuracy | N/A | No YAML catalog or scenario data changed. |
| 8. Public status accuracy | PASS (pending landing) | `docs/reference/api.md` updated; `docs/guide/web-ui.md` (outside Phase 128 strict ownership) flagged in handoff for optional follow-up sync. |
| 9. Navigation & links | PASS | Verified with `uv run --no-sync mkdocs build --strict` and `uv run --no-sync python scripts/validate_docs_links.py`. |
| 10. Provider-context alignment | PASS | No provider instruction contradictions introduced. |

## Verification Results

All commands executed via `uv run --no-sync` and `npm --prefix frontend` in the prepared Phase 128 worktree:

| Command | Result |
|---|---|
| `uv run --no-sync pytest tests/api/test_replay_authorization_production.py tests/api/test_frame_read_authority.py tests/api/test_local_replay_identity.py tests/api/test_stock_replay_pairing.py tests/api/test_frame_access_audit.py tests/api/test_replay_audit.py tests/api/test_replay_access_log_privacy.py tests/api/test_private_replay_layout.py tests/api/test_targeting_production.py tests/api/test_targeting_exposure.py tests/api/test_fog_of_war.py tests/api/test_map_data.py tests/api/test_openapi_frontend_contract.py -q` | **176 passed in 45.56s** (0 skipped, 0 failed) |
| `uv run --no-sync ruff check api/ tests/api/` | **All checks passed** |
| `uv run --no-sync python scripts/generate_openapi_types.py --check` | **Passed** (`frontend/src/types/openapi.generated.ts` current) |
| `uv run --no-sync python scripts/validate_test_evidence.py` | **Passed** (`583` annotated definitions, `153` behavioral oracles, `0` errors) |
| `uv run --no-sync python scripts/validate_docs_links.py` | **Passed** (`invalid_diagnostic: true`, `invalid_exit_code: 1`, `valid_exit_code: 0`) |
| `uv run --no-sync mkdocs build --strict` | **Passed** (`Documentation built in 3.00 seconds`) |
| `npm --prefix frontend run lint` | **Passed** (`eslint src/`, 0 errors) |
| `npm --prefix frontend test -- --run` | **100 test files passed (100), 676 tests passed (676)** in 4.18s |
| `npm --prefix frontend run build` | **Passed** (`tsc -b && vite build`, built in 23.72s) |
| `git diff --check` | **Passed** (0 whitespace/conflict issues) |

Suites intentionally not run in this slice: core simulation `standard` / `slow-only` / `benchmark-only` / `slow-benchmark` / `terrain` / `e2e` partitions (no files under `stochastic_warfare/` or `data/` were modified).

## Postmortem

- **Scope:** On target — closed every remaining REM-041 Required proof bullet (strict client-side `SIDE_FOW` scope validation, full authorized side-projection canvas overlays and interactions across markers/opaque tracks/trails/arcs/hit-testing/sidebars/sensor-circles, frame/side selection clearing, operator FOW overlay hardening, real production-run auth/audit/legacy/persistence proofs, and API documentation sync).
- **Quality:** High — zero TypeScript/ESLint/Ruff issues, clean separation between `SIDE_FOW` and `PRIVILEGED_ENGINE` UI trees, zero archive reads on denied calls, strict fail-closed validation on both server and client.
- **Integration:** Fully proven end-to-end across FastAPI, SQLite, POSIX private identity/audit stores, OpenAPI generated types, and React/Vitest UI boundaries.
- **New deficits:** None discovered.
- **Residual limitations:**
  - Private disk permission enforcement (`0o700`/`0o600` owner checks) in `api/private_replay_state.py` requires POSIX filesystems (Linux / WSL / container); non-POSIX hosts fail closed on local pairing/audit provisioning by design.
  - `docs/guide/web-ui.md` lines 464-485 still describe the pre-Phase-128 local FOW toggle limitations (file was outside Phase 128 strict ownership; noted in handoff for coordinator/REM-049 sync).
  - Non-frame run endpoints (`/api/runs/{id}`, `/events`, `/narrative`, `/terrain`, `/analytics`) remain operator/unscoped surfaces and are never called by player replay sessions; broader multi-tenant RBAC across non-frame endpoints is out of scope for REM-041.
- **Action items:** Coordinator to apply shared registry updates (`docs/remediation-backlog.md`, `docs/development-phases-block14.md`, `docs/devlog/index.md`) when landing Phase 128 on `main`.
