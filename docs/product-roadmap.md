# Product Roadmap

The product is a deterministic simulation and analysis engine. A researcher
should be able to reproduce an observation, change one declared input, and
identify precisely which results are comparable. Phase numbers are not the
order of product acceptance.

| Milestone | Acceptance test | What would not suffice |
|---|---|---|
| 1. Stabilize | Preserve existing work and references. Audit the exact test partitions and run standard, API and E2E against identified inputs. | A test count from an earlier checkout, collection only, or a run with moving inputs. |
| 2. Connect | Use one prepared runtime for CLI and service. Verify equivalent stops, persisted events and authorized replay after restart. Test ownership of configuration, decisions, concurrent scopes and continuation across scale changes. | A load-only test, a comparison at a tick cap reported as a win, or code that creates an owner but never executes it. |
| 3. Make experiments accountable | Verify resource conservation and reproducible decisions. Reconcile every requested seed and show both resolved-only uncertainty and the limits from missing outcomes. | Quietly replacing failed seeds, ignoring censored runs, or treating repeated development trials as independent confirmation. |

The [runtime contract](specs/research-spine.md) defines result semantics.
Use the [engineering view](engineering-backlog.md) for gaps, the
[ranked ledger](remediation-backlog.md#ranked-issues) for dispositions and
the [record](remediation-history.md) for prior evidence.
