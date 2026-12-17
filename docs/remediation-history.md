# Historical Record

Use this record to recover why a decision was made. The
[development log](devlog/index.md) preserves the chronology. The
[ranked ledger](remediation-backlog.md#ranked-issues) retains each original
finding, including cases where later evidence superseded an earlier matrix.
Closed findings are not new work orders.

| Record | Entries to consult |
|---|---|
| Early runtime and loading corrections | REM-001–012: start with [checkpoint restoration](remediation-backlog.md#rem-001-exact-checkpoint-restoration) and [API lifetime](remediation-backlog.md#rem-003-background-execution-can-outlive-database-ownership). |
| Test and documentation integrity | REM-013–015, 022–026: [partition coverage](remediation-backlog.md#rem-013-ci-and-local-commands-concealed-excluded-python-suites). REM-015 closed early and has only a ranked row. |
| Shared analysis and runtime identity | REM-017–019: [analysis construction and evidence](remediation-backlog.md#rem-017-analysis-tools-can-manufacture-false-green-results). |
| Earlier persistence and evidence boundaries | REM-027–031, 034: [claim inventory](remediation-backlog.md#rem-030-catalog-wide-historical-outcome-claims-lack-production-validation) and [event time](remediation-backlog.md#rem-034-production-combat-events-use-sentinel-timestamps). |
| Consolidation and cost | REM-052–053 remain subject to the [release condition](remediation-backlog.md#evidence-legend); [REM-055](remediation-backlog.md#rem-055-transactional-fow-integrity-adds-material-production-runtime-cost) preserves both the regression and its disposition. |

Do not erase a failed study when software changes. [Phase 117](devlog/phase-117.md)
records the earlier attempt; the [open engineering work](engineering-backlog.md)
remains separate from that record.
