# Engineering Backlog

This index groups unresolved entries by the boundary a test must cross.
Follow each link for the reproduction, scope and next proof. The
[ranked rows](remediation-backlog.md#ranked-issues) own priority and status.
A partial candidate is not a closure.

| Boundary | Open or queued work |
|---|---|
| Runtime configuration | [REM-040 projection](remediation-backlog.md#rem-040-validation-campaign-conversion-silently-loses-era-identity), [REM-050 optional settings](remediation-backlog.md#rem-050-escalation-and-dew-scenario-configuration-is-not-behaviorally-authoritative) |
| Time and ownership | [REM-016 scale transitions](remediation-backlog.md#ranked-issues), [REM-035 membership](remediation-backlog.md#rem-035-battle-membership-collapses-each-side-pair-into-one-topology), [REM-036 command topology](remediation-backlog.md#rem-036-production-c2-lacks-a-loaded-communications-topology), [REM-045 scheduler](remediation-backlog.md#rem-045-scripted-scenario-actions-lack-a-typed-exact-once-runtime-owner), [REM-046 continuation](remediation-backlog.md#rem-046-active-deception-state-is-not-checkpoint-complete) |
| Resource ledgers | [REM-020 demand](remediation-backlog.md#rem-020-march-and-combat-logistics-demand-is-not-applied), [REM-021 authority](remediation-backlog.md#rem-021-abstract-supplies-and-live-fuelammunition-have-split-authority), [REM-038 treatment](remediation-backlog.md#rem-038-medical-treatment-lacks-an-automatic-casualty-lifecycle), [REM-039 maintenance](remediation-backlog.md#rem-039-maintenance-lacks-automatic-registration-and-spares-driven-repair) |
| API and reporting | [REM-041 authorization](remediation-backlog.md#rem-041-player-facing-targeting-exposure-lacks-caller-authorization), [REM-049 reporting](remediation-backlog.md#rem-049-web-ui-replay-export-editor-and-analysis-semantics-are-incomplete) |
| Evidence | [REM-047 retained failure](remediation-backlog.md#rem-047-73-easting-misses-the-source-synchronous-engagement-signature), [REM-048 packaging](remediation-backlog.md#rem-048-packaged-accepted-evidence-lacks-a-no-git-attestation-boundary), [REM-054 performance semantics](remediation-backlog.md#rem-054-performance-approximations-failed-frozen-semantic-validation) |
| Other domain gaps | [REM-032](remediation-backlog.md#rem-032-guerrilla-blending-has-no-semantic-runtime-owner), [REM-033](remediation-backlog.md#rem-033-surrender-and-pow-handling-have-no-production-transaction), [REM-037](remediation-backlog.md#rem-037-cbrn-has-no-typed-scheduled-action-boundary), [REM-042](remediation-backlog.md#rem-042-compatible-roles-do-not-encode-physical-mountdirector-topology), [REM-043](remediation-backlog.md#rem-043-threat-selection-lacks-an-availability-aware-contract), [REM-044](remediation-backlog.md#rem-044-sensor-fusion-lacks-sourced-covariance-provenance), [REM-051](remediation-backlog.md#rem-051-battle-resolution-resets-unrelated-detection-scan-history) |

Add a new owner at the subsystem boundary, not as a scenario-specific
branch in `SimulationEngine`. Require the real consumer, a negative control
and a continuation test for each new stateful path. A short transport
regression does not discharge the other rows in its group.
