---
name: cross-doc-audit
description: "Audit documentation against implementation and current evidence. Use after a phase, architecture or API change, data/catalog update, documentation rewrite, or when status and capability claims may have drifted."
---

# Audit Documentation Consistency

Follow `CODEX.md`. Perform this audit read-only unless the user or current
implementation task separately authorizes remediation.

## Build the Audit Inventory

Start with the changed claim, not a tour of every roadmap. Use the docs map in
`CODEX.md` and search for other current pages or examples making the same
claim. For a phase audit, also reconcile its block roadmap, backlog row, index
and devlog. For a repository-wide audit, cover all current surfaces. Check
claims independently against production source, typed schemas, data or fresh
command evidence; the writer's list is a starting point, not the boundary.

## Perform the Checks

Report `PASS`, `FAIL`, or `N/A` with a written reason for each applicable area:

1. **Roadmap and devlog alignment**: planned scope, status, phase index,
   deviations, and known limitations agree.
2. **Remediation traceability**: every surfaced gap has an owner/status and
   closed items link to sufficient evidence.
3. **Contract accuracy**: specifications match typed interfaces, validation,
   failure semantics, state, and persistence.
4. **Production evidence**: declared, loaded, wired, enabled, exercised,
   outcome-affecting, and persisted/exposed claims are supported at every
   applicable stage.
5. **Architecture accuracy**: dependency direction, production path, module
   ownership, optional gates, and stateful dependencies match source.
6. **API accuracy**: documented signatures, models, defaults, response fields,
   examples, and frontend types match the real boundary.
7. **Data and catalog accuracy**: scenario, era, unit, equipment, doctrine,
   commander, and organization listings match actual files and semantics.
8. **Public status accuracy**: capability, phase, test, scenario, and catalog
   claims have fresh evidence and disclose exclusions and limitations.
9. **Navigation and links**: new pages are routed correctly, referenced files
   exist, and internal links resolve.
10. **Provider-context alignment**: intentionally maintained legacy guidance
    does not contradict `CODEX.md`.

Do not accept imports, constructors, source-string searches, mocks, no-crash
runs, or matching documentation text as behavioral proof.

For a current test count, inspect the actual passing result from this change
on the final inputs and environment. If it doesn't match, is unavailable,
or a new run is required, run the applicable test command or mark the count
unverified. Collection alone is not a passing result.

The strict docs build is required. Inspect a passing build result on these
exact inputs and environment, or run the command below. Run it afresh when
required. A failed build fails the audit; if a required build cannot run,
report the audit incomplete, not passed.

```powershell
uv run --no-sync mkdocs build --strict
```

## Report Findings

For every failure, provide severity, exact file and line, the conflicting
evidence, and the smallest coherent remediation. Separate:

- phase blockers;
- tracked limitations;
- stale or misleading public claims;
- cosmetic cleanup.

Do not edit files as part of a read-only audit. Hand authorized fixes to
`$update-docs`, then rerun the failed checks against the resulting diff.
