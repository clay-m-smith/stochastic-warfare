# Packaged Historical Evidence Attestation

**Status:** Implemented (Phase 135 / REM-048)

**Owner:** Phase 135 / REM-048

## Purpose and Scope

Phase 117 established the fail-closed repository `HistoricalClaimLedgerLoader`, which verifies accepted historical backtest evidence using Git ancestry, committed execution-ledger verification, committed predeclaration verification, post-execution code/dependency drift checks, live study-plan loading, and fresh `SimulationRuntimeFactory` preparation.

Production Docker images and installed Python wheels intentionally omit both `.git` and `docs/`. This specification defines the canonical build-time attestation boundary, non-documentation evidence boundary, and semantically equivalent fail-closed no-`.git` runtime verification required to publish verified `production_validated` claims from packaged distributions without weakening the repository contract.

## Canonical Boundaries

1. **Canonical non-`docs/` evidence directory**:
   - Relative to the package data owner root: `data/validation/packaged_evidence/`
     - Application-tree (Docker image): `<application_root>/data/validation/packaged_evidence/`
     - Python distribution (wheel): `<site_packages>/stochastic_warfare/resources/data/validation/packaged_evidence/`
   - Contains exclusively the exact attested JSON artifact files referenced by `accepted_evidence` claims in `data/validation/historical_claims.yaml`.
   - Every file must be a regular, unaliased (`st_nlink == 1`), non-symlink JSON file. Missing files, extra files, subdirectories, symlinks, hardlinks, and inode aliases fail closed.
   - `AcceptedHistoricalEvidence.artifact_path` accepts canonical repository-relative JSON paths under `data/validation/packaged_evidence/` (canonical non-`docs/` boundary) as well as legacy repository-only fixture paths under `docs/evidence/`. Production packaged distributions must never require `docs/` to exist.

2. **Canonical build-time attestation receipt**:
   - Relative to the package root: `stochastic_warfare/_claim_provenance.json`
   - Sealed cryptographically inside `stochastic_warfare/_build_identity.json` (`source_manifest_sha256` covers every owned source file including `stochastic_warfare/_claim_provenance.json`).
   - Conversely, `stochastic_warfare/_claim_provenance.json` records `source_manifest_without_receipt_sha256` (the canonical digest of all owned source files excluding `_claim_provenance.json` and `_build_identity.json`), preventing a receipt from being transplanted onto modified application source or from another build.
   - For source distributions (`sdist`), `PACKAGED_EVIDENCE_ATTESTATION.json` carries the clean-Git repository attestation and is sealed into `SOURCE_MANIFEST.json`, enabling offline wheel rebuilds from an `sdist` without `.git` while preserving tamper rejection.

3. **Strict separation from synthetic fixture receipts**:
   - Synthetic test fixtures (`fixture_receipt.py` / `no_git_receipt.py`) use `schema_version: 1` and `purpose: "synthetic-fixture-only"`.
   - Production packaged attestations use `schema_version: 2` and `purpose: "packaged-accepted-evidence-attestation"`.
   - Production runtime verification strictly rejects any synthetic fixture receipt.

## Requirements

### Build-Time Attestation Issuance

Before `.git` and `docs/` are discarded during Docker image construction (`Dockerfile` multi-stage `attestation-build`) or wheel/sdist builds (`build_hooks.py`):

1. Confirm the repository is a clean Git checkout at the exact expected 40-hex lowercase commit (`HEAD == SOURCE_REVISION`). Dirty trees, mismatched revisions, symlinks, and untracked build inputs fail closed.
2. Execute the complete repository `HistoricalClaimLedgerLoader(repository_root).load(...)` audit, verifying:
   - full claim-source inventory across all surfaces (API, frontend, tests, docs, scenarios, workflows);
   - every claim content digest and ledger self-digest;
   - every accepted artifact via `load_historical_artifact` (full receipt/evaluation/verdict/eligibility recomputation);
   - Git ancestry (`predeclaration_revision <= execution_commit <= build_commit`), committed predeclaration plan contract, committed execution ledger digest and claim bindings, and zero code/dependency drift (`stochastic_warfare`, `api`, `scripts/run_historical_backtest.py`, `pyproject.toml`, `uv.lock`);
   - fresh `SimulationRuntimeFactory().prepare(...)` and `prepared.build(...)` production-input parity.
3. Verify byte-for-byte parity between the clean source repository and the staged runtime root (`application_source_manifest` excluding generated identity/receipt, public YAML catalog manifest, and canonical packaged evidence manifest) with zero extra, missing, symlinked, or hardlinked files.
4. Emit `stochastic_warfare/_claim_provenance.json` (canonical strict JSON, sorted keys, no duplicate keys, no non-finite numbers, strict integer types, self-digested with `receipt_sha256`) binding:
   - `schema_version: 2`, `purpose: "packaged-accepted-evidence-attestation"`, `revision`, `artifact_layout`;
   - `source_manifest_without_receipt_sha256`;
   - `catalog_sha256`, `catalog_file_count`;
   - `evidence_root`, ordered `evidence_files` (`path`, `size`, `sha256`), `evidence_manifest_sha256`;
   - `ledger_path`, `ledger_bytes_sha256`, `ledger_sha256`, `projected_ledger_sha256`;
   - `repository_audit` (`build_commit`, `clean_worktree: true`, `full_claim_audit_passed: true`, `production_validated_claims`);
   - ordered `claims`, each binding `claim_id`, `repository_path`, `scenario_path`, `content_sha256`, ordered `metric_bindings`, and `artifact`:
     - `study_id`, `artifact_path`, `packaged_artifact_path`, `artifact_file_bytes_sha256`, `artifact_sha256`;
     - `plan_path`, `plan_bytes_sha256`, `plan_sha256`, `sources_sha256`, ordered `source_ids`;
     - `execution_commit`, `execution_ledger_path`, `execution_ledger_sha256`;
     - `predeclaration_revision`, `predeclaration_plan_path`, `predeclaration_contract_sha256`;
     - `intended_use`, `event_scope`;
     - `git_proof` (`build_commit`, `execution_commit_is_ancestor_of_build`, `predeclaration_is_ancestor_of_execution`, `predeclaration_plan_matches_contract`, `execution_ledger_verified_at_commit`, `code_and_dependencies_unchanged_since_execution` — all strictly `true`);
     - `production_inputs` (`scenario_path`, `data_root`, `variant_id`, `source_fingerprint`, `config_fingerprint`, `authored_roster`, `data_revision`, `data_file_count`, `effective_era_id`, `era_config_sha256`, `era_runtime_contract_sha256`, `loaded_roster`, `loaded_typed_roster`, `catalog_revision`, `doctrine_catalog_fingerprint`, `loaded_roster_loadout_fingerprint`, `initial_unit_assignments`).
5. Seal the staged package via `write_build_identity(staged_root, revision, artifact_layout=...)`.
6. Self-verify the staged no-`.git` root immediately after sealing.

### No-`.git` Runtime Verification

When `HistoricalClaimLedgerLoader` loads a ledger:

1. **Git-first invariant**: If a `.git` marker exists at the application root (or any ancestor when no verified `BuildIdentity` bounds a nested installed package), the repository Git verification path is mandatory. A broken or dirty Git worktree must never fall back to a packaged attestation receipt.
2. **Empty accepted evidence**: Existing zero-accepted behavior is preserved cleanly. In a sealed packaged distribution, an unexpected file or symlink under `data/validation/packaged_evidence/` still fails closed.
3. **Nonempty accepted evidence without `.git`**:
   - Discover `package_root` via `find_application_root` and load + verify `BuildIdentity` (`load_verified_build_identity`).
   - Confirm `self._repository_root` equals the exact data owner for `build_identity.artifact_layout` (`package_root` for `application-tree`; `package_root / "stochastic_warfare/resources"` for `python-distribution`).
   - Capture root, source files, catalog YAML manifest, packaged evidence manifest, identity bytes, and receipt bytes using unaliased regular-file checks (`lstat`, `O_NOFOLLOW`, `st_nlink == 1`, disjoint inodes).
   - Verify `receipt_sha256`, exact schema keys, `schema_version == 2`, `purpose == "packaged-accepted-evidence-attestation"`, `revision == build_identity.commit`, `artifact_layout == build_identity.artifact_layout`.
   - Verify `_claim_provenance.json` is sealed inside `build_identity.source_manifest_sha256`, and `receipt.source_manifest_without_receipt_sha256` equals the live source manifest excluding `_claim_provenance.json`.
   - Verify `catalog_sha256`, `catalog_file_count`, `ledger_bytes_sha256`, `ledger_sha256`, `projected_ledger_sha256`, and exact `evidence_files` / `evidence_manifest_sha256`.
   - For every accepted claim in exact ordered 1-to-1 correspondence with `receipt.claims`:
     - Reload and fully recompute the packaged artifact JSON via `load_historical_artifact` (verifying `PASS`, `promotion_eligible`, `reason_codes == ()`, `dirty == False`, `artifact_sha256`, and file byte digest).
     - Verify claim-metric semantics against live scenario `documented_outcomes` and `claim_bindings`.
     - Reload the live study plan YAML from `data/validation/historical_studies/...`, validate `validate_historical_runtime_scope` against live scenario and `data/`, and verify `plan_bytes_sha256`, `plan_sha256`, `predeclaration_contract_sha256`, `sources_sha256`, and `source_ids`.
     - Verify every explicit `git_proof` boolean is strictly `True` and `git_proof.build_commit == build_identity.commit`.
     - Execute live `SimulationRuntimeFactory().prepare(...)` and `prepared.build(...)` on the packaged scenario and `data/`, confirming `prepared.code_revision.dirty is False` and exact equality across all 14 `production_inputs` fields against both `artifact.execution` and `receipt.claims[*].artifact.production_inputs`.
   - Recapture root, catalog, evidence directory, source manifest, identity, and receipt after verification to reject TOCTOU mutation.

### API Data-Root Identity Boundary

- `api/routers/scenarios.py` normalizes `settings.data_dir` to a lexical-absolute path before scanning or reading scenarios, preventing a relative `data_dir` from aliasing `application_root / "data"` across working directories.
- External, renamed, copied, or symlinked data roots never inherit canonical `production_validated` claims and receive synthetic `unsupported` summaries (`reason_codes: ["missing_ledger_identity"]`).

## Non-Goals

- Does not weaken Git-first verification in checkouts or allow fallback from broken Git worktrees.
- Does not introduce asymmetric PKI key management or network trust lookups at runtime; build-time verification binds directly to the immutable container/wheel image bytes via `BuildIdentity`.
- Does not ship `docs/`, `tests/`, `.git/`, or `.github/` inside the final Docker runtime image.
- Does not tune physical weapon, sensor, morale, or damage parameters to manufacture a passing historical backtest.

## Completion Evidence Matrix

| Stage | Required Evidence |
| --- | --- |
| Declared | Strict Pydantic/canonical schemas for packaged attestation receipt, sdist attestation, canonical non-`docs/` evidence path, and `reveille_engagement_1991` scenario/study/claim declarations reject malformed inputs. |
| Loaded | `HistoricalClaimLedgerLoader` loads both repository Git checkouts and no-`.git` packaged distributions (Docker `application-tree` and wheel `python-distribution`) with identical claim metadata. |
| Wired | `Dockerfile` Stage 2, `build_hooks.py`, `HistoricalClaimLedger._validate_accepted_evidence`, `api/routers/scenarios.py`, `scripts/verify_no_git_receipt.py`, and `scripts/check_image_catalog_http.py` all consume the single canonical attestation boundary. |
| Enabled | `N/A` — accepted-evidence verification is an integrity contract, not a runtime feature toggle; empty vs. nonempty accepted-evidence controls and Git vs. no-`.git` controls are verified. |
| Exercised | A genuine clean, independently predeclared, zero-calibration-override historical vignette (`reveille_engagement_1991`) achieves a promotion-eligible production `PASS`, is accepted in the repository ledger, built into a real no-`.git` Docker image, and verified over live HTTP. |
| Outcome-affecting | Complete fail-closed tamper matrix proves mutations to revision, source manifest, receipt, foreign receipt, ledger, claim, plan, source references, artifact, evidence directory (missing/extra/symlink/hardlink), production inputs, broken `.git`, and API data-root identity are rejected. |
| Persisted/exposed | Attestation receipt and packaged artifact persist in the immutable image/wheel; FastAPI `/api/scenarios` and `/api/scenarios/<id>` expose the identical `production_validated` claim-level disposition with zero `.git` and zero `docs/`. |

## Verification Plan

1. Unit & tamper-matrix tests (`tests/unit/validation/test_packaged_evidence_attestation.py`, `tests/unit/validation/test_no_git_receipt.py`, `tests/unit/validation/test_historical_acceptance.py`, `tests/unit/validation/test_historical_integrity.py`).
2. Wheel & sdist packaging contract tests (`tests/contracts/repository_policy/test_application_artifacts.py`, `tests/contracts/repository_policy/test_wheel_catalog_staging.py`, `tests/contracts/repository_policy/test_fixture_receipt_wheel.py`).
3. Packaged API & data-root identity drift tests (`tests/api/test_historical_claims_packaged.py`, `tests/api/test_application_artifact.py`, `tests/api/test_scenarios.py`).
4. Clean predeclaration + 20-seed held-out production backtest (`scripts/run_historical_backtest.py`) for `reveille_engagement_1991`.
5. Real Docker image build (`docker build --build-arg SOURCE_REVISION=...`) from clean acceptance commit, confirming absence of `/app/.git` and `/app/docs`, passing `verify_no_git_receipt.py --verify-attestation`, passing live HTTP catalog parity (`scripts/check_image_catalog_http.py`), and failing closed on in-container tamper.
6. Static, data, evidence, OpenAPI, and strict docs gates (`ruff check`, `validate_scenario_data.py`, `validate_test_evidence.py`, `validate_docs_links.py`, `generate_openapi_types.py --check`, `mkdocs build --strict`).
