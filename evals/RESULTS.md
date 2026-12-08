# Eval results

Each suite's latest run. The suite's own results document holds the run command, the pass bar,
the per-case grades, the commit it ran against, and the Inspect logs.

| Suite | Verdict | Date | Model | Results |
|---|---|---|---|---|
| Memory feed gate | Pass | 2026-09-03 | `openai/gpt-5` | [evals/memory](memory/RESULTS.md#memory-feed-gate) |
| Lesson cases | Pass: pull ships alone | 2026-11-12 | `anthropic/claude-opus-5-5`, `anthropic/claude-sonnet-5-5` | [evals/memory](memory/RESULTS.md#lesson-cases) |
| Consolidation | Pending | Not run yet | `anthropic/claude-haiku-5-5` | [evals/dreaming](dreaming/RESULTS.md) |
| Learning review | Pending | Not run yet | `anthropic/claude-sonnet-5-5` | [evals/learning](learning/RESULTS.md) |
| Preference cases | Pending | Not run yet | `anthropic/claude-sonnet-5-5` | [evals/memory](memory/RESULTS.md#preference-cases) |

Evals stay out of CI (ADR 0138). A pull request that changes a stage's lens, the memory preamble,
or a default model reruns the matching suite, records the run in the suite's results document,
and updates its row here.
