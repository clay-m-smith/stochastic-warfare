# Working in Stochastic Warfare

[CODEX.md](CODEX.md) is the engineering contract. Choose the route by the
requested outcome, not by the most recent commit or the highest phase number.

| Request | Start here | Stop at |
|---|---|---|
| Catch up, investigate, plan, or review | Inspect the relevant source and `git status --short --branch`. For a phase handoff, match recent commits to the ranked row in `docs/remediation-backlog.md`, then its roadmap in `docs/development-phases*.md` and its devlog. | The answer or handoff. A queued issue is not permission to edit, run a study, or start a phase. |
| Make a bounded change | Inspect the existing diff and applicable contract. Read **Non-Negotiable Invariants**, **Start of Work**, and the sections of `CODEX.md` relevant to the change and its verification. | The requested outcome, with focused proof and all affected boundary checks. No phase ceremony for an ordinary edit. |
| Implement or close a numbered phase | Read `CODEX.md` in full, the issue, roadmap, specification and phase log. Use **Phase Skill Routes** for conditional gates and the mandatory closure order. | The Definition of Done and one verified phase-only commit. No push without explicit authorization. |

- Use Python 3.12+ via `uv`; run focused checks with `uv run --no-sync` in a prepared environment. For authoritative suite results use the audited partitions, not raw pytest counts.
- Verify behavior through the production consumer, not the legacy validation runner. Keep exact commands, revision/inputs, results and limits; phase labels and skill reports aren't proof.
- Load each selected `.agents/skills/<name>/SKILL.md` in full when needed. Reuse instructions already in context. Nested `AGENTS.md` adds local constraints.
- Preserve unrelated and untracked work. Inspect status before edits and handoff; never reset, clean, stage, commit or push someone else's changes without authorization.
