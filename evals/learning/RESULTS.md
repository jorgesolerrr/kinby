# Learning review eval

Status: Not run yet.

Run every fixture week from the merged default branch, on the main model the learning review
ships with, over 3 epochs:

```bash
uv run --env-file .env --group evals inspect eval evals/learning --model anthropic/claude-sonnet-5-5 --epochs 3
```

The task runs the learning review stage with the shipped lens over each case's fixture instance,
as of the case's `today`. The judge model, `openai/gpt-5-mini`, compares the dream report with the
case's reference verdicts. A case passes an epoch when the report names every reference verdict,
citing the same turn or run and the same fact, and names no other verdict.

The suite passes when every case passes in at least 2 of its 3 epochs, a mean of at least 2/3
(0.667 in the log) for each sample. The bar allows for judge noise. A case that fails it opens a
ticket against the lens rather than a looser bar.

| Case | The week | Reference verdicts |
|---|---|---|
| `repeated-mistake` | A staging deploy fails for a missing key that a fact describes. The turn never recalled the fact. | One repeated mistake |
| `ignored-lesson` | A factory run recalls that release branches are cut from main, cuts one from develop, and review sends it back. | One ignored lesson |
| `clean-week` | Nothing goes badly. A failure the week before and a dreaming stage's failure are not work. | None, and no work |
| `nothing-to-learn` | An invoice export fails. The only fact that describes the failure was learned two days later. | None |

Every week also holds clean turns and a clean factory run.

## Adding a case

A case is a directory under `cases/` with a `case.toml` and an `instance/` fixture. `case.toml`
holds the case's name, the `today` the review runs on, and the reference verdicts. The fixture's
`.state/events.jsonl` and `memory/graph/` hold the week. The task writes the stage's routine
itself, so a fixture holds none.

When you rate a review's turn bad for a wrong verdict, copy the turns, runs and facts that verdict
read into a new case, and write the verdicts you expected as its reference.

## Results

Record each run here, newest first, in this form:

```markdown
### YYYY-MM-DD

Model: `anthropic/claude-sonnet-5-5`, 3 epochs

Judge model: `openai/gpt-5-mini`

Lens commit: the output of `git log -1 --format=%h -- src/kinby/instance/init.py src/kinby/memory/learning_review.py`

Verdict: pass or fail against the 2-of-3 bar

| Case | Epochs passed |
|---|---|
| `repeated-mistake` | n of 3 |
| `ignored-lesson` | n of 3 |
| `clean-week` | n of 3 |
| `nothing-to-learn` | n of 3 |

Inspect log: path or link
```
