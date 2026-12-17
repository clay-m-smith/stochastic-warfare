# Research runtime contract

The unit of execution is one fresh, strict `RuntimeSession` built from a
prepared variant and an explicit seed. There is no alternate evaluation engine.
The target is reproducible programmatic analysis, not interactive play.

## Observations and stops

- A terminal step ends execution. Only a natural terminal resolves the outcome.
  `max_ticks` is a right-censored observation, even when the old comparison
  returned a side or `draw`. A natural terminal on the last allowed tick wins
  precedence. An exception or cancellation is not a terminal observation.
- Keep raw comparison evidence for compatibility. Export `status`, `winner`,
  `natural_terminal`, `right_censored` and `leader_at_cutoff` together. Persist
  the same projection seen at the CLI and show no victory on capped old rows.
- Dense `win_SIDE` vectors measure **a natural win observed by the horizon**,
  not eventual victory. A censored observation does not resolve a loss.
  Reject evidence contradicting its own stopping condition, including
  unsupported legacy `max_ticks` provisional-leader win vectors (`1.0` on a
  right-censored cutoff) without silently rewriting stored rows. For conditional
  rates, account separately for resolved, censored and failed seeds. Do not
  impute, retry selectively or pair different seed populations.
- Demonstrate CLI/HTTP equivalence, storage, reopen and authorized replay using
  the same inputs. A bounded transport check is not a historical backtest.

## Ownership and negative tests

The campaign owns once-only scheduled completions, including non-prefix
completion for unordered schedules. Bind to the exact ordered declarations;
reject altered schedules, invalid completion and time inconsistencies before
restore. Prove fresh continuation and rewind while preserving the empty wire
format. Dispatch parameters must retain their types through JSON encoding.
A standalone manager binds the context schedule on first use; a prepared engine
pins it at construction, even when empty. A staged restore plan is valid only
for the same manager and schedule binding. Do not add scenario-specific engine
hooks. Configuration must reach its typed owner or be rejected before stepping.

A timed automatic checkpoint must contain the terminal cause when a deadline
and a checkpoint coincide. During checkpoint restore, a rejected staged payload
leaves the live run usable. A late writer failure after validation is different:
without a shared restore transaction, the engine closes the session to further
steps, results, provenance, and checkpoints. Retry only on a fresh session.

Under the versioned study format, the raw winner indicator remains a
comparison for compatibility. A cutoff cannot satisfy a winner gate, even
if its raw comparison is in range. Counts observed at the stated boundary
are still observable. Preserve the exact original diagnostic vectors.

Report software checks, archived historical results and any new inference
separately. Development or reused inputs cannot establish independence. A
preflight cannot change a verdict. No edits to frozen evidence or historical
acceptance envelopes are authorized by this contract.

## Run a reproducible batch

Use the same `PreparedScenario` to build fresh sessions. This example runs
from the repository root; the short clock limit is intentional.

```python
from pathlib import Path
from stochastic_warfare.simulation.runtime import AnalysisVariant, SimulationRuntimeFactory
from stochastic_warfare.tools.monte_carlo import run_monte_carlo
from stochastic_warfare.tools.research_control import ControlAction, ResearchController

data = Path("data")
prepared = SimulationRuntimeFactory().prepare(
    data / "scenarios/test_campaign/scenario.yaml",
    data,
    (AnalysisVariant(variant_id="base"),),
)
batch = run_monte_carlo(prepared, variant_id="base", seeds=[9, 4, 0], max_ticks=2)
assert batch.requested == batch.resolved + batch.censored + batch.failed
for observation in batch.outcomes:
    print(observation.seed, observation.status, observation.winner)

control = ResearchController(prepared, "base", seed=9, max_ticks=2)
control.execute(ControlAction.ADVANCE, observed=control.observe())
receipt = control.execute(ControlAction.CHECKPOINT, observed=control.observe())
branch = ResearchController(prepared, "base", seed=9, max_ticks=2, resume=receipt)
assert branch.observe() == receipt.after
```

`seeds` is an ordered, nonempty sequence of distinct nonnegative integers.
Each attempt uses a fresh session. Failures remain in sequence as `run_failed`
or `invalid_evidence`; cancellation aborts rather than returning a partial
sample. Each side's `resolved_wilson_95` is a marginal Wilson score interval
for a win **conditional on resolution** (draws count in the denominator).
It assumes independent, identically sampled trials; distinct IDs alone
cannot establish this. With no resolutions the estimate and interval are
`None`. `requested_win_bounds` instead treats all failed and censored seeds
as unknown, reporting the extremes for this finite list, not a confidence
interval. For the method see [Wilson (1927)](https://doi.org/10.1080/01621459.1927.10502953).

The controller is single-owner. Each action consumes the exact observation
object, even a checkpoint or a stop without elapsed time. `HALT` ends local
control without a result. A failed step closes control. A checkpoint receipt
is trusted local state, not an authenticated input or a copy of an external
policy. These are run controls, not an order execution API.
