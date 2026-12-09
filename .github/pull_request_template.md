## Evals

Evals stay out of CI (`docs/adr/0138-memory-eval-bars-and-hourly-zero-recall-notices.md`). A change
to one of these reruns the suite beside it, and records the run in that suite's `RESULTS.md` and in
`evals/RESULTS.md`:

| Change | Suite |
|---|---|
| The consolidation lens and prompt, in `src/kinby/instance/init.py` or `src/kinby/memory/consolidation.py` | `evals/dreaming` |
| The learning review lens and prompt, in `src/kinby/instance/init.py` or `src/kinby/memory/learning_review.py` | `evals/learning` |
| The memory preamble, in `src/kinby/core/prompt.py` | `evals/memory`: preference and lesson cases |
| A default model | Every suite that runs on it |

- [ ] I reran the matching eval suite, or this changes no stage lens, memory preamble or default
      model.
