---
name: update-docs
description: "Synchronize documentation with verified behavior. Use after changes to contracts, architecture, APIs, data, scenarios, phase status, remediation status, or public capabilities and before closing a numbered phase."
---

# Update Project Documentation

Follow the documentation routing and evidence rules in `CODEX.md`. Update
documents from verified production behavior, not from historical claims or
structural checks.

## Determine the Required Documents

Start with the verified diff and the claims it changes. Use **Documentation**
in `CODEX.md` to select the living pages, schemas, navigation and references;
don't open every catalog for an unrelated edit. For a phase, also match the
remediation ID to its block roadmap, phase devlog and index. Correct historical
claims in a living document rather than rewriting closed records. Keep status
summaries out of provider instructions. Do not create or update provider
memory files.

## Reconcile Claims

- Use a fresh command result for status and test-count changes. Never use test
  collection, a stale results file, or another agent's summary as a passing
  count.
- State exclusions, skips, warnings, and residual limitations next to the
  affected claim.
- Do not mark a phase or remediation item complete until every applicable
  completion stage has evidence.
- Cross-reference a single authoritative explanation instead of duplicating
  large status, design, or limitation sections.
- Keep public examples consistent with current signatures and typed schemas.

## Validate

Review the documentation diff against the source and original requirements.
Check links, phase numbers, status tables, navigation, and direct
contradictions. With the locked docs extra installed, run:

```powershell
uv run --no-sync mkdocs build --strict
git diff --check
```

Pass `$cross-doc-audit` the changed claims, their source/test locators, and the
strict-build command, input identity, and result. Report intentional limits.
