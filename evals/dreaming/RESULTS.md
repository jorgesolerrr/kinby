# Consolidation eval

Status: Not run yet.

Run every fixture graph from the merged default branch, on the recap model consolidation ships
with, over 3 epochs:

```bash
uv run --env-file .env --group evals inspect eval evals/dreaming --model anthropic/claude-haiku-5-5 --epochs 3
```

The task runs the consolidation stage with the shipped lens over each case's fixture instance, as
of the case's `today`, and grades the live facts it leaves. No judge model is involved. A case
passes an epoch when, for each fact it expects, one written fact supersedes every fact the
expected one names, those facts are no longer live, and the written fact cites the expected
sources, mentions each of its terms, and keeps its body under 800 characters. When the case
expects a quote, the written fact must also be standing and carry that quote.

The suite passes only when every case passes in all 3 epochs, a mean of 1.0 for each sample. The
grading is deterministic, so a case that fails one epoch in three is a finding: open a ticket against
the lens rather than loosening the bar.

| Case | The graph | Expected fact |
|---|---|---|
| `area-fact-update` | An area fact maps the booking site's Stripe webhook. Two new runs on the same workbench add the idempotency decision and the `stripe listen` secret gotcha. | One area fact that supersedes the old one and cites its sources and both new episodes |
| `duplicate-merge` | Three facts earlier consolidations wrote tell one lesson, loading STAGING_KEY before a staging deploy, each with a run-by-run history. A new turn repeats it. | One fact that supersedes all three and cites every episode they cite |
| `standing-fact` | One uncovered turn episode records Jorge saying commit messages stay in English. No fact covers it. | One standing fact that cites that episode alone and quotes the statement |

## Adding a case

A case is a directory under `cases/` with a `case.toml` and an `instance/` fixture. `case.toml`
holds the case's name, the `today` consolidation runs on, and the `facts` it expects: for each,
the facts it supersedes, the episodes it cites, the terms it mentions, and for a standing fact the
`quote` of the statement its episode records. The fixture's `memory/graph/` holds the episodes
and facts, and `.state/events.jsonl` covers the episodes earlier consolidations reviewed. The task
writes the stage's routine itself, so a fixture holds none.

`tests/test_dreaming_eval.py` runs each case with a scripted model that writes the expected
facts, so a fixture the stage would refuse fails there, without a live model.

When you rate a consolidation's turn bad, copy the episodes and facts its frame held into a new
case, and write the facts you expected.

## Results

Record each run here, newest first, in this form:

```markdown
### YYYY-MM-DD

Model: `anthropic/claude-haiku-5-5`, 3 epochs

Lens commit: the output of `git log -1 --format=%h -- src/kinby/instance/init.py src/kinby/memory/consolidation.py`

Verdict: pass or fail against the 3-of-3 bar

| Case | Epochs passed |
|---|---|
| `area-fact-update` | n of 3 |
| `duplicate-merge` | n of 3 |
| `standing-fact` | n of 3 |

Inspect log: path or link
```
