# Phase 135 — Package-bound accepted historical evidence (REM-048)

**Status: Complete (`REM-048` closed on `main`, backed by zero-calibration-override `reveille_engagement_1991.phase135.v3` 40/40 natural-terminal `PASS`, build-time no-Git attestation, wheel/sdist checks, and real offline no-Git Docker HTTP smoke).**

## Summary

Phase 135 closes [REM-048](../remediation-backlog.md#rem-048-packaged-accepted-evidence-lacks-a-no-git-attestation-boundary) by turning packaged accepted historical evidence from a zero-accepted-only preparation boundary into a complete build-time-issued, fail-closed, no-Git runtime verification contract backed by one genuine, independently predeclared, zero-calibration-override production `PASS`.

Design contract: [docs/specs/packaged-historical-evidence.md](../specs/packaged-historical-evidence.md).

## Key changes

### 1. Canonical non-`docs/` evidence boundary & build-time attestation issuer
- Added `data/validation/packaged_evidence/` as the single canonical non-`docs/` evidence directory (excluded from `_data_tree_revision` in `runtime.py`, keeping `data_revision` invariant across evidence acceptance commits while keeping `docs/` excluded from Docker images and Python distributions).
- Implemented `stochastic_warfare/validation/historical_backtest/packaged_attestation.py` and `scripts/issue_packaged_evidence_attestation.py`:
  - Runs the full Git `HistoricalClaimLedgerLoader.load_with_audit(...)` on a clean checkout before `.git` and `docs/` are discarded.
  - Emits one strict canonical receipt (`stochastic_warfare/_claim_provenance.json`, `schema_version: 2`, `purpose: "packaged-accepted-evidence-attestation"`, sealed inside `stochastic_warfare/_build_identity.json`) binding revision, `source_manifest_without_receipt_sha256`, catalog manifest, packaged evidence manifest, full and projected ledger digests, study plans, source bindings, Git ancestry proofs, and all 14 live `SimulationRuntimeFactory().prepare(...).build(...)` production-input identities.
  - For sdist->wheel offline rebuilds without `.git`, `build_hooks.py` emits `PACKAGED_EVIDENCE_ATTESTATION.json` (sealed inside `SOURCE_MANIFEST.json`) from a clean checkout, and `stochastic_warfare/build_source.py` (`emit_wheel_attestation_from_sdist`) transforms it into `stochastic_warfare/_claim_provenance.json` using pure Python stdlib.
- Updated `Dockerfile` to a 3-stage build (`frontend-build`, `attestation-build`, final `python:3.12-slim` runtime image) with `UV_PYTHON_INSTALL_DIR=/opt/uv-python` and `PYTHONDONTWRITEBYTECODE=1`, proving `/app/.git`, `/app/docs`, `/app/tests`, and `/src` are absent in the final image.
- Updated `.dockerignore`, `.github/workflows/build.yml`, `scripts/verify_no_git_receipt.py` (`--verify-attestation --expected-commit`), and `scripts/check_image_catalog_http.py` (`--checkout-reference-json`, `--expect-accepted-scenario`).

### 2. Fail-closed no-Git runtime verification & API data-root boundary
- Upgraded `HistoricalClaimLedger._validate_accepted_evidence()` in `stochastic_warfare/validation/historical_backtest/claims.py` to enforce the Git-first invariant (never falling back from a broken or dirty `.git` worktree), preserve zero-accepted packaged behavior while failing closed on stray files in `data/validation/packaged_evidence/`, and verify build-time receipts fail-closed in genuine no-Git packages (`application-tree` and `python-distribution`) with live `SimulationRuntimeFactory().prepare(...).build(...)` parity, TOCTOU recapture, and symlink/hardlink (`st_nlink != 1`)/inode-aliasing rejection.
- Hardened `api/routers/scenarios.py` (`_lexical_data_dir`, `_historical_validation`) so relative or external data roots cannot alias the canonical package `data/` root.

### 3. Genuine zero-calibration-override historical vignette & independent production `PASS`
- Authored compact historical vignette `data/scenarios/reveille_engagement_1991/scenario.yaml`: **Reveille Engagement (25 February 1991, Company B, 4th Tank Battalion, Al Burqan Oil Field, Kuwait)** — 13× `m1a1` deployed across Company B's 3-platoon + CO defensive battle line (`x=1200`, `y=1650/1950/2000/2300`, `spread=255.4 m`) vs 35× `t72m` advancing in three battalion company columns (`x=4400`, `y=1600/2000/2400`), **zero `calibration_overrides`**, stock catalog unit definitions, oil-smoke `visibility_m: 800`, authored solely from LtCol Dennis P. Mroczkowski, USMCR (1993, HQMC History & Museums Division).
- Registered `reveille_engagement_1991` in `tests/validation/historical/test_accuracy.py` (`("blue", "force_destroyed")`, 47 evaluator scenarios / 49 shipped scenarios) and verified `scripts/evaluate_scenarios.py --seed 42 --no-details --scenario reveille_engagement_1991` reports **1 OK, 0 with issues**.
- Authored strictly independent study plan `data/validation/historical_studies/reveille_engagement_1991_phase135.yaml` using disjoint primary outcome sources (`usmc_4th_mardiv_history_2000` and `gao_nsiad_92_94`, `validation_source_relationship: independent`), with 3 gating metrics (`iraqi_active_tanks_remaining` in `[0, 1]`, `usmc_abrams_destroyed` in `[0, 0]`, `iraqi_tanks_destroyed` in `[25, 35]`) and `confidence: 0.95`, `minimum_joint_coverage: 0.80`.
- **Clean `main` 3-commit predeclaration -> execution -> acceptance sequence**:
  - Predeclaration commit (Commit A): `6e9e95b4840001255d559eafd37cfdad5aa0410f`
  - Immutable `predeclaration_revision` binding & execution commit (Commit B): `a2cb3f8fa7069472cd2130e2ebe00f442b8e5e38`
  - Held-out disjoint seeds: `13700..13739` (`n=40`; prior diagnostic seeds `1`, `42`, `13500..13519`, `13600..13639` retired in `diagnostic_seed_intervals`)
  - Result: **`status: "PASS"`, `promotion_eligible: true`, `promotion_reason_codes: []`**, **40/40 (100%)** joint successes, **40/40 natural-terminal runs (0 right-censored)**, **Clopper-Pearson 95% lower confidence bound = `0.927842 >= 0.80`**.
  - Artifact: `data/validation/packaged_evidence/reveille_engagement_1991_phase135.json` (`artifact_sha256: 7f9018ec7b1ce0bd92cb5e5d07373c72e1eef9da50c5a8839773b9b85889f87a`).
  - Zero code drift after Commit B (`git diff --quiet a2cb3f8fa7069472cd2130e2ebe00f442b8e5e38 HEAD -- stochastic_warfare api scripts/run_historical_backtest.py pyproject.toml uv.lock`).

## Verification evidence

- `tests/unit/validation/test_packaged_evidence_attestation.py` (30 tests): covers `application-tree` and `python-distribution` positive issuance & verification, CLI subprocess isolation, offline sdist->wheel rebuild + tamper rejection, dirty/wrong-commit/`docs`-present/`.git`-present issuer rejection, 22-vector fail-closed tamper matrix, Git-first no-fallback from corrupt `.git`, and zero-accepted unexpected evidence rejection.
- `tests/api/test_historical_claims_packaged.py` (3 tests): verifies real FastAPI server in no-Git `application-tree` with Python bytecode generation enabled (`write_bytecode=True`) returns identical `production_validated` claim projections, rejects external/symlinked/relative-outside `data_dir` identity drift, and fails closed on tampered packaged evidence.
- `tests/contracts/repository_policy/test_application_artifacts.py` + `tests/api/test_application_artifact.py` + `tests/unit/validation/test_historical_integrity.py` + `tests/validation/scenarios/test_catalog_contract.py` + `tests/validation/historical/test_accuracy.py -m "not slow"`: real sdist & offline-rebuilt wheel WITH live `production_validated` evidence, installed-wheel FastAPI verification (`reveille_engagement_1991` `production_validated`, `73_easting` `unsupported`), and 53-scenario catalog integrity.
- Real offline no-Git Docker image smoke on final Commit C (`docker build --build-arg SOURCE_REVISION=$(git rev-parse HEAD)`): verifies `/app/.git`, `/app/docs`, `/app/tests`, `/app/.github`, `/src` are absent, runs `verify_no_git_receipt.py --verify-attestation --expected-commit <HEAD>` offline (`--network none`), runs live container FastAPI `check_image_catalog_http.py --expect-accepted-scenario reveille_engagement_1991` matching checkout SHA-256 across all 53 scenarios, and confirms in-container artifact/receipt/scenario tampering fails closed.

## Prior hosted image check (no accepted claims)

[Docker Build run 32891641426, attempt 1](https://github.com/clay-m-smith/stochastic-warfare/actions/runs/32891641426/job/97944694264)
passed at historical commit `8138889f5a8d7cbc5ee81ce176d5f62d2d4267c7` with zero accepted claims (`unsupported`). That baseline is superseded for release-attestation behavior by Phase 135 above.

## Postmortem

- **What worked cleanly**:
  - Keeping `data/validation/packaged_evidence/` under `data/validation/` kept `data_revision` unchanged between Commit B and Commit C while keeping `docs/` 100% excluded from images and distributions.
  - Separating checkout attestation (`issue_packaged_evidence_attestation.py` emitting `PACKAGED_EVIDENCE_ATTESTATION.json`) from pure-stdlib sdist->wheel transformation (`emit_wheel_attestation_from_sdist`) preserved setuptools's zero-runtime-dependency isolated build backend.
  - Deploying Company B's 13 M1A1s across realistic platoon/HQ battle positions and the 35 Iraqi T-72Ms in three company columns eliminated centroid collapse and produced 40/40 natural-terminal `PASS` runs on final stabilized `main` with zero calibration overrides.
- **Defects caught by real end-to-end execution and independent verification (all fixed before landing)**:
  1. Directory inode self-collision in `capture_packaged_evidence_manifest` (checked `evidence_dir` against ancestor directory inodes while preserving file-level aliasing rejection).
  2. Tracked `.claude/` files excluded by `.dockerignore` causing Stage 2 dirty Git audit (scoped exclusion to `.claude/settings.local.json` and `.claude/scheduled_tasks.lock`).
  3. Multi-stage `uv` managed Python interpreter path (`UV_PYTHON_INSTALL_DIR=/opt/uv-python` copied into Stage 3, verified under `--network none`).
  4. Lazy `__pycache__` creation tripping `_root_chain_state` (checked directory identity `(st_dev, st_ino, S_IFMT)`, set `PYTHONDONTWRITEBYTECODE=1`, and tested with `write_bytecode=True`).
  5. Independent verifier findings on `reveille_engagement_1991` (registered in `test_accuracy.py` with 47/49 counts and deployed non-superimposed platoon/company lines retiring v2 seeds and executing clean `v3` on fresh `13700..13739`).
- **Residual boundaries / non-goals**:
  - Package-bound attestation binds runtime artifacts to the exact clean Git build commit and sealed source/catalog/evidence trees; cryptographic publisher/cosign signatures and external KMS trust anchors remain outside this local-release boundary.
