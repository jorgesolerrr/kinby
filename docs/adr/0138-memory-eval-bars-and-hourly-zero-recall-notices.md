# Memory eval pass bars, freshness, and hourly zero-recall notices

Amends [ADR 0063](0063-the-hub-aggregates-usage-live-and-stores-none.md) and [ADR 0103](0103-the-hub-owns-channels-and-an-instance-notifies-only-when-it-chooses-to.md).

Ticket [#1570](https://github.com/jorgesolerrr/kinby/issues/1570). The memory feed gate last ran on 2026-09-03 and the lesson cases ran on 2026-11-12, while the dreaming and learning suites still say "Status: Not run yet". ADR 0134 recorded 0 of 90 factory runs recalling a fact over 892M tokens, noticed only when someone checked by hand. ADR 0137 then shipped standing facts and a memory preamble whose end-to-end behaviour has no eval case yet.

## Decision

- **Each eval suite runs on the model its stage ships with, over 3 epochs.** Consolidation (`evals/dreaming`) runs on `models.recap` (`anthropic/claude-haiku-5-5` as the current baseline) and passes only when every case passes in all 3 epochs: its grading is deterministic, so a flake is a real finding. Learning review (`evals/learning`) runs on `models.main` (`anthropic/claude-sonnet-5-5`, judge `openai/gpt-5-mini`) and passes when every case passes in at least 2 of 3 epochs, allowing for judge noise. A failure opens a ticket against the lens or preamble rather than loosening the bar.
- **Preference cases measure the stated-preference trace in two phases.** A **preference case** runs thread A in default approval mode (auto-denying any waiting approval so a missing or bad quote fails cleanly instead of hanging) and then runs a fresh thread B on the same instance once thread A's recap drains. It scores `stated` (thread A wrote a standing fact with a verified quote) and `honoured` (thread B's work follows the preference) separately, alongside a `control` arm that skips thread A. Over 3 epochs, the control arm must honour at most 1 of 3 per case, and the real arm must pass both `stated` and `honoured` in at least 2 of 3 per case. Consolidation's one-episode standing-fact fallback is tested in `evals/dreaming` rather than mixed into preference cases. The `lessons` pull arm drops its injected `SYSTEM.md` line and exercises the shipped preamble.
- **Evals stay out of CI and track freshness by commit.** Each suite's `RESULTS.md` records the model and the commit of the prompt or lens it ran against. A pull request that changes a stage's lens, the memory preamble, or a default model reruns that suite, prompted by a checkbox in `.github/pull_request_template.md`. Each suite also reruns when a new model family becomes the default. `evals/RESULTS.md` holds a short summary table of every suite's latest verdict, date, and model for `README.md` to link to.
- **The hub sweeps recall hourly and raises a zero-recall instance notice.** Every hour, and once after `recover`, the hub queries each running instance's last-24h recall via `stats.get` over `/control`. It evaluates two scopes separately: the instance's own turns (chat and non-dreaming routines) and each **line**'s factory runs (joined by `line_id` in the hub). Either scope raises a zero-recall **instance notice** when it had at least 5 work units in the last 24 hours, 0 recalled a fact, and the instance holds at least 1 live fact. Active notices stay in memory (ADR 0063: no usage stored in SQLite), appear in `InstanceSummary.notices`, and clear on the next sweep once recall resumes or 24-hour work drops below 5. Channel notifications go through the outbox keyed by `(instance_id, scope, UTC date)` so the user hears at most once per UTC day while zero persists. Playground recall share itself stays private.

## Considered options

- **Run evals in CI.** Rejected. Paid model calls need provider keys and add cost and flakiness to every PR.
- **Watch recall only on the playground through a home-instance routine.** Rejected. Every user deserves to learn when an instance's memory goes dark, without configuring a routine or a new channel.
- **Have each instance check its own log and call `notification.raise` (as ADR 0103 does for routines).** Rejected. An instance's event log carries `run_id` without `line_id`, and splitting chat from lines matters: on an instance that both chats and owns a line, one chat recall would hide 0 of 15 factory runs. The hub already joins `stats.get` with `factory_runs` for usage.
- **Count standing facts in the prompt as recalls.** Rejected. Injecting a standing fact on every turn would keep recall share above zero even when search and workbench recall break completely.
- **Inject the standing fact synthetically for thread B when thread A fails `stated`.** Rejected. Running thread B on the real post-thread-A instance keeps `honoured` an honest end-to-end measure while `stated` pinpoints thread-A misses.

## Consequences

- `anthropic:claude-haiku-5-5` joins the shipped price map so manifests and eval fixtures validate it.
- `stats.get` separates an instance's own turns from factory runs inside recall reporting so the hub sweep does not conflate them.
- The hub runs an hourly background sweep over `/control` for running instances while keeping SQLite free of usage tables.
- A fresh instance with zero live facts or a quiet day with fewer than 5 turns or runs stays silent.
- The web app renders the zero-recall notice with an action that opens the instance's Stats tab.
