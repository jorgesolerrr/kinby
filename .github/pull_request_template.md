## Evals

Evals stay out of CI (ADR 0138). A change to one of these reruns the suite beside it, and records
the run in that suite's `RESULTS.md` and in `evals/RESULTS.md`:

| Change | Suite |
|---|---|
| The consolidation lens | `evals/dreaming` |
| The learning review lens | `evals/learning` |
| The memory preamble, in `src/kinby/core/prompt.py` | `evals/memory`: preference and lesson cases |
| A default model | Every suite that runs on it |

- [ ] I reran the matching eval suite, or this changes no stage lens, memory preamble or default
      model.
