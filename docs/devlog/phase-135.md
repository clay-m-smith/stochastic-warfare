# Phase 135 — Package-bound evidence

**Status: verifier preparation in progress; REM-048 release work remains
queued. No attestation has been issued.**

## Prior hosted image check (no accepted claims)

[Docker Build run 32891641426, attempt 1](https://github.com/clay-m-smith/stochastic-warfare/actions/runs/32891641426/job/97944694264)
passed at historical commit `8138889f5a8d7cbc5ee81ce176d5f62d2d4267c7`. That
image built without `/app/.git`, and both its one-tick runtime check and
packaged historical-status check passed with an `unsupported` disposition and
**no accepted claim IDs**. That hosted result belongs strictly to `8138889`;
it does not certify later commits or supply a qualifying `PASS` artifact or
release attestation.

## Verifier inputs, not release authority

The verifier preparation slice inspects facts already checked by the repository
validator without issuing verdicts, signing receipts, selecting a trusted
publisher, executing a historical study, or changing any claim disposition.
The shipped ledger currently contains no accepted references.

- `HistoricalClaimLedgerLoader.inspect_checked_inputs(path)` takes the full
  audit path and returns immutable metadata for that exact input (raw byte
  digest, canonical full and packaged-projection digests, and ordered per-claim
  checked bindings). An invalid full audit produces no output even if a
  reduced projection would pass.
- `stochastic_warfare/catalog_ownership.py`, `build_hooks.py`, and
  `stochastic_warfare/validation/historical_backtest/{staged_catalog,fixture_receipt,no_git_receipt}.py`
  enforce public-only catalog staging into wheels and no-Git receipt
  verification (`scripts/check_staged_claim_catalog.py`,
  `scripts/verify_no_git_receipt.py`, `scripts/check_image_catalog_http.py`).
- All ancestry, eligibility, plan, production-input, and per-claim metric
  checks remain in their existing owners. Post-check records are **not** proof
  of release immutability, publisher identity, or installed package bytes.

Package issuance, distribution trust, exact installed-subject checks, tamper
controls, a genuine eligible nonempty claim, and a fresh no-Git image release
verification remain open in
[REM-048](../remediation-backlog.md#rem-048-packaged-accepted-evidence-lacks-a-no-git-attestation-boundary).
