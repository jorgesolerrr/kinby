# kinby against OpenBot (openbot.run)

Source: https://github.com/nightly-labs/openbot, the repository behind openbot.run (inspected 2026-11-29, commit `a516d480`, `main`, version 0.81.1, shallow clone). PolyForm Noncommercial 1.0.0, copyright Synthetify Labs sp. z o.o. Its README says "ready for production use. A new release ships almost every day" (`openbot:README.md:13`). Compared against kinby at `555e897` (`main`, in sync with `origin/main`).

This is not the OpenBot of `openbot-ideas.md`. That file covers CopilotKit/openbot, a multi-tenant template. This one is a desktop product with 12,300 stars.

Nine background agents each read both repositories for one area. Every claim below points at a file and line in those commits, prefixed `kinby:` or `openbot:`. A claim marked "doc only" rests on OpenBot's own docs and nobody checked it in code. I re-checked by hand the claims the conclusions rest on: the memory delivery default, the two search implementations, OpenBot's access defaults, the absence of worktrees and of a pull-request action in OpenBot, kinby's container creation call, the dropped inbound chat text, and OpenBot's first commit. Nothing was run. PolyForm Noncommercial is incompatible with Apache-2.0, so kinby can take ideas from OpenBot and no code.

## The honest fit summary

They are not the same product. They are the same category, and the pitch sentences nearly match: "persistent AI teammates" (`openbot:README.md:6`) against "personal AI teammate" (`kinby:README.md:3`). Under the sentence, the two made opposite bets.

OpenBot never calls a model. Every agent is somebody else's CLI (Codex app-server, the Claude Agent SDK, and about sixteen more through ACP), and OpenBot is the layer above them: queue, sessions, injected tools, failover, chat UI, phone apps, team servers (`openbot:src/backend/provider-drivers.ts:644-1426`). kinby runs its own loop, a two-node LangGraph graph that calls the model API and passes every tool call through its gate (`kinby:src/kinby/core/turn_runner.py:574-580`).

That one difference explains most of what follows. OpenBot gets flat-rate subscriptions, eighteen agent CLIs and every vendor's loop quality for free, and in exchange it cannot check, budget or measure what the agent does below `turn/start`. kinby controls every call and pays API rates for it.

On everything a new user sees in the first hour, OpenBot is far ahead. It is about eleven times kinby's product code (roughly 1.17M lines against 100k), has shipped 124 desktop releases in 108 days against zero, and has native apps for five platforms. The two repositories were created one day apart (2026-08-11 and 2026-08-12), so the gap is throughput and not head start: OpenBot lands 800 to 1,200 commits a week with two or three people driving agents, kinby 57 to 79 with one.

kinby is ahead in four places, and all four follow from owning the loop:

1. The gate. kinby asks before a write by default and parks the turn durably. OpenBot's default is full access to the user's real machine with every approval answered `accept` unseen.
2. The software factory. Per-run worktrees, step results read from git and GitHub by code, counted send-backs, babysitting to merge-ready. OpenBot's workflows have none of that and cannot open a pull request.
3. Memory design: episodes, cited facts, tombstones that block relearning, a learning review, cost accounting, live-model evals with a control arm.
4. Ownership: Apache-2.0, no vendor service anywhere in the path.

The uncomfortable part is point 3. kinby's memory is better designed and worse delivered. For the plain case of "I told you my preference last week", OpenBot works today and a default kinby instance mostly does not. Details in the memory section. That is the first thing to fix, because memory is the thesis.

So the answer to "is it the same as kinby" is no, and the answer to "are we behind" is yes, on breadth, polish, reach and users, by a margin one person will not close by matching features. What is left that is kinby's own is real, and it is narrower than the README thesis claims.

## Where OpenBot comes from

OpenBot's first commit is titled "Implement Grok Bot UI shell" (`e6b7be70`, 2026-08-12), the second "Build Grok-style bot workspace". It started as a clone of the product kinby studied in `grokbot-ideas.md`, and it still ships a Grok Bot importer that maps agents, instructions, skills, routines and memories one to one (`openbot:README.md:390-394`). The team is nightly-labs, a crypto-wallet group from Poland. The crypto angle in the product is small: a NEAR Intents wallet agents can pay from, and an Aave plugin.

It is source-available, not open source. Anyone using it for work needs a paid seat (€10 a month for one person, €25 for two, hosted servers €30 to €100, per openbot.run/pricing). Versions up to 0.1.11 stay Apache-2.0, which is nine days of work (`openbot:README.md:731-735`). Analytics are on by default (`openbot:ANALYTICS.md:127`, doc only). Of its 5,481 open issues, about 5,000 were filed by the in-app feedback bot `openbotgit[bot]`, which is the best evidence of real installs and also a backlog nobody can read.

Both codebases are mostly agent-written. 77% of kinby's merged pull requests come from `agent/` branches. 38 of OpenBot's last 100 commits carry a Claude co-author trailer, and its `AGENTS.md` rules run to 423 lines.

## Runtime and the agent loop

**kinby.** `boot_instance` builds one event log, a `LangGraphRunner`, a recap writer, snapshots, a dispatcher and a scheduler (`kinby:src/kinby/core/runtime.py:87-120`). A turn is `START -> model -> tools -> model`, checkpointed to SQLite (`kinby:src/kinby/core/turn_runner.py:574-580`, `:1562-1576`). The system prompt is assembled from named, versioned sections (`kinby:src/kinby/core/prompt.py:117-187`). Context is bounded three ways: a saved output per oversized tool result, cleared results from earlier turns, and compaction stored as a thread event and applied at send time (`kinby:src/kinby/core/saved_outputs.py:21-49`, `kinby:src/kinby/core/sent_history.py:40-52`, `:119-126`). Budgets are hard: steps, tokens and seconds per turn, USD per day, and an unpriced model is refused (`kinby:src/kinby/core/turn_runner.py:963-1025`, `:1621-1625`, `kinby:src/kinby/core/budgets.py:67-76`). Providers are Anthropic and OpenAI (`kinby:src/kinby/core/models.py:31-41`).

**OpenBot.** One internal protocol, `AgentClient`, whose vocabulary is the Codex app-server's (`thread/start`, `turn/start`, `turn/steer`, `item/tool/call`). The Claude, ACP and Pi clients translate into it (`openbot:src/backend/agent-client.ts:31-99`). OpenBot's own tools reach each CLI by that CLI's extension point: Codex dynamic tools, in-process SDK MCP servers for Claude (`openbot:src/backend/claude-client.ts:3040-3079`), a loopback HTTP MCP server for ACP agents (`openbot:src/backend/local-mcp-bridge.ts:112`). All of them come back to one router (`openbot:src/backend/agent/openbot-tool-router.ts:725`). The CLI's own shell and file tools never pass through OpenBot. Even helper calls go through a CLI, and a "custom OpenAI-compatible endpoint" runs on OpenCode or Pi (`openbot:packages/contracts/src/ipc-custom-providers.ts:22-24`).

What OpenBot built around that is the mature part:

- A message to a busy agent is queued, editable, reorderable, and can be steered into the live turn (`openbot:src/backend/agent/drain-scheduler.ts:695-777`, `:821-830`, `openbot:src/backend/agent/queue-controls.ts:246-391`). kinby refuses it with `ThreadBusy` (`kinby:src/kinby/core/turns.py:674-678`).
- A provider error on a turn that has not acted yet puts the messages back in the queue and runs them on a backup model. An agent has up to 8 ordered backups, and a usage limit holds the queue until the reset time (`openbot:src/backend/agent/turn-lifecycle.ts:1999-2035`, `openbot:src/backend/agent/usage-limit-gate.ts:264-312`). kinby has no retry or fallback of its own. The turn fails.
- Up to 20 accounts per provider, pooled (`openbot:src/backend/agent/provider-account-pool.ts:50-98`).
- A provider switch keeps the conversation: the new session gets a 32,000-character handoff packet plus `history_search` tools (`openbot:src/backend/agent/handoff-history.ts:7-13`).
- OpenBot asks the CLI to compact at 80% of the window, and again just before the prompt cache expires on an idle thread over 200,000 tokens, so the summary is paid at cached prices (`openbot:src/backend/agent/context-compaction.ts:37`, `openbot:src/backend/agent/cache-expiry-compaction.ts:1-61`).
- At boot it marks open deliveries orphaned and reconciles them against the CLI's own session history (`openbot:src/backend/agent/boot-recovery.ts:176-260`, `:431-481`).

OpenBot has no ceiling on spend. Cost is an estimate from totals the CLI reports (`openbot:src/backend/agent/usage-pricing.ts:161-208`), and seven grep terms for a budget matched only the NEAR wallet.

kinby's coding clients are batch subprocesses, `claude -p` and `codex exec`, result only, with no streaming or steering (`kinby:src/kinby/core/coding_clients.py:265-300`). That is the same CLI OpenBot drives live as its main runtime.

**Verdict.** OpenBot is the more finished product runtime by a wide margin. kinby is the cleaner agent runtime, about 5,000 lines one person can read against tens of thousands of per-CLI workarounds (the providers doc alone is 2,070 lines, most of it bug history). kinby's lead is control: exact per-call cost, budgets, a gate over every call, a prompt it fully owns. Its cost is metered API pricing, which is the single largest practical disadvantage against "use the AI plan you have".

Not determined: two agents independently failed to find what closes a kinby turn that was running, not parked, when the process died. Parked turns resume from their checkpoint (`kinby:src/kinby/core/turn_runner.py:678-730`). A mid-flight one appears to stay open in the log. Worth a look.

## Threads, the event log and the contract

**kinby.** One `instance.sqlite` per instance, six tables (`kinby:src/kinby/instance/database.py:14-51`). Events are small typed facts, 30 types, with a gapless per-thread sequence, never rewritten (`kinby:src/kinby/core/events.py:158-206`). `thread.subscribe` takes the replay, the head and the live queue under the append lock, so a client resuming with `after_sequence` sees no gap and no duplicate (`kinby:src/kinby/core/events.py:208-227`, `kinby:packages/contract/src/client.ts:227-231`). Each turn is bracketed by workspace snapshots in a shadow git repository, and a revert can itself be reverted (`kinby:src/kinby/core/turns.py:501-546`).

**OpenBot.** One `openbot.db` per host at schema version 71. Every write goes through `dispatch(commandId, events, project)`: events, projection updates and a command receipt in one transaction, so a retried command returns the stored result (`openbot:src/backend/database/database-core.ts:112-159`). The README calls it a command log with read projections. In practice the projections are the source of truth. Event payloads are whole conversation snapshots, and four mechanisms delete or rewrite them: a streaming write replaces its predecessor, a snapshot prunes earlier ones, a message delete scrubs every earlier event, and a background job compacts old events (`openbot:src/backend/database/conversation-writer.ts:993-1104`, `openbot:src/backend/database/deleted-thread-messages.ts:77-94`). The reason is recorded: one user's database reached 17 GB (`openbot:src/backend/AGENTS.md:80`, doc only). The replay function has no production caller.

On top of that store OpenBot has a great deal kinby lacks: side threads with parallel lanes, branching a conversation, message delete, pins, reactions, unread marks, paged history, per-viewer sync with opaque cursors (`openbot:src/backend/agent-threads/agent-thread-store.ts:233-262`, `openbot:src/main/team-api/sync-logs.ts:571-593`). It has no workspace undo, and a branch does not roll files back.

**Verdict.** OpenBot wins on conversation features, by months of work. kinby wins on log design. OpenBot wins on persistence discipline, which matters more than it sounds: kinby has no schema version for `instance.sqlite`, while OpenBot has 64 frozen, contiguous migrations checked against released schemas in CI (`openbot:src/backend/openbot-database-schema.ts:28-65`).

Two soft spots on kinby's side. Every streamed chunk is a permanent `message.delta` row and `ModelCompleted` carries no text (`kinby:src/kinby/core/turn_runner.py:1659-1664`, `kinby:src/kinby/contracts/models.py:489-492`), so `events` will bloat the way OpenBot's snapshots did, only slower. And `ThreadTurnStartCommand` has no request id (`kinby:src/kinby/contracts/models.py:833-839`), so a turn start whose answer is lost on a dropped socket can be sent twice.

## Memory and learning

This is the area that matters most, and the result is mixed.

**What kinby's knowledge graph is.** A flat directory of markdown files under `memory/graph/`, one per node, with frontmatter (`kinby:src/kinby/memory/graph.py:56-89`, `:221-229`). Two node kinds, fact and episode. The only edges are two frontmatter lists, `sources` (fact to episodes) and `supersedes` (fact to facts). There are no entity nodes, no index, no embeddings, and every read parses every file. "Graph" is generous. It is a provenance-linked fact store in plain files. Ingestion pipeline, backfill and short-term memory are in `CONTEXT.md` and have no code.

**What kinby does with it** is real and careful. A recap worker writes an episode after each closed turn or factory run stop, with a retrospective and the tool path (`kinby:src/kinby/memory/recap.py:149-200`, `:262-273`). Nightly consolidation frames the 20 oldest uncovered episodes with related facts and asks for one `consolidate` call. Code then refuses any fact citing fewer than two episodes, citing a source outside the frame, or relearning something the user forgot (`kinby:src/kinby/memory/consolidation.py:400-453`). Supersession is append-only, forgetting is a tombstone, pruning needs age plus coverage plus no live citation. A weekly reflection proposes skills and routines under approval (`kinby:src/kinby/memory/reflection.py:39-59`). A weekly learning review picks turns with a failed tool, a second attempt or a bad rating, and names repeated mistakes and ignored lessons (`kinby:src/kinby/memory/learning_review.py:93-126`). Stats carry memory tokens and which facts no work ever recalled.

**How memory reaches the model in kinby** is the weak point. Only the profile is injected. `MemoryDelivery` defaults to `NONE` and the one caller that sets another value is the eval (`kinby:src/kinby/core/turn_runner.py:535`, `kinby:evals/memory/task.py:748-755`). The lesson eval's "pull" arm, which the results treat as the shipping behaviour, depends on a line the eval writes into `SYSTEM.md` itself: "Before you start a task, search your memory for it with `memory_search`" (`kinby:evals/memory/task.py:143`, `:462`). A fresh instance's `SYSTEM.md` is "You are a personal AI teammate." (`kinby:src/kinby/instance/init.py:38-43`). The search-first sentence ships only in the coding-client and workbench prompts (`kinby:src/kinby/core/prompt.py:297`). And search is a count of query words that appear as substrings in a node's description and subjects, capped at 20 hits (`kinby:src/kinby/memory/graph.py:136-149`).

**OpenBot's memory** is a list of strings of at most 500 characters in SQLite, 256 per agent by default, scoped per agent, per channel, per messaging connection and per website (`openbot:src/backend/memory-store.ts:10-18`). It has no provenance, no history and no tombstones. What it does have is the delivery path:

- Two tiers. "Essential" memories, up to 8,192 bytes, are in every prompt under a label that says to follow them like the user's instructions (`openbot:packages/contracts/src/agent-memory-context.ts:3`, `openbot:src/backend/agent/developer-instructions.ts:256-257`). Later turns get only a delta, which keeps the prompt cache.
- The rest are searchable through FTS5 with BM25, prefix terms and a fallback for unspaced scripts (`openbot:src/backend/agent-memory-store.ts:260-303`).
- The system prompt tells the agent to search "before you ask the user to repeat one" and to save durable preferences (`openbot:src/backend/agent/developer-instructions.ts:589-595`).
- A background review runs every 20 turns or after 15 idle minutes, on the cheaper model, and emits add, update and forget operations (`openbot:src/backend/agent/memory-review.ts:48-51`, `:355-451`). The same pass writes or revises skills automatically by default, with a guard that rejects a revision dropping more than a quarter of the text (`openbot:src/backend/agent/skill-learning.ts:34-45`).

Neither side uses embeddings.

**The trace that decides it.** The user says once, "I prefer invoices as PDF, never Word." In OpenBot the agent is told to save it, or the review picks it up within 20 turns, and next week it is either already in the prompt or one prompted BM25 search away. In a default kinby home instance, nothing asks the model to call `remember`. The recap may judge a bare preference "trivial chat" and drop it. One statement cannot become a fact because a fact needs two episodes. Next week the model has to decide by itself to search, and its query has to share a literal word with the episode.

**Evidence.** kinby's memory eval recorded 5/5 must-pass at 19% of the stuffing arm's tokens (2026-09-03), and on the three lesson cases only memory can decide, control scored 1/36 against 34/36 for pull (`kinby:evals/memory/RESULTS.md:17-43`, `:150-179`). So memory changes behaviour when it is consulted. The dreaming and learning suites say "Status: Not run yet" (`kinby:evals/dreaming/RESULTS.md:3`, `kinby:evals/learning/RESULTS.md:3`). And ADR 0134 records that on 2026-11-22, 0 of 90 factory runs had recalled a fact, over 892M tokens, because a refactor had cut workbench steps off from memory. The fix is in, and that is still the newest field measurement in the repo. OpenBot has no behaviour evals at all, only a scripted fake-provider test (`openbot:scripts/memory-review-e2e.ts:22-38`).

**Verdict.** OpenBot remembers facts about the user and delivers them. kinby remembers what the agent did and tries to learn from it, and delivers neither reliably to an ordinary chat. kinby's design is clearly better and nothing in OpenBot matches episodes, provenance, forget-stays-forgotten or the learning review. Today that lead is partly ambition, and OpenBot could add a memory eval faster than kinby could add a desktop app.

## Factories against workflows and agent teams

**kinby factory.** A folder with `factory.yaml`, prompts, tools and hooks, validated strictly (`kinby:src/kinby/factories/file.py:327-351`). Five step kinds: agent (engine kinby, claude or codex), command, code, wait, approve. The shape is an ordered line with bounded back-edges and `when` guards. The hub decides and the workbench container executes, one step at a time per workbench (`kinby:src/kinby/hub/runs.py:1014-1026`). The parts that make it work unattended:

- Each run has its own git worktree and branch, with stacked bases (`kinby:src/kinby/core/run_worktrees.py:29-63`).
- A step's result is what a check hook reads from git, GitHub and files, typed and enforced. It is never the agent's own report (`kinby:src/kinby/workbench/steps.py:450-463`, `kinby:src/kinby/hub/runs.py:1778-1794`).
- Retries and send-backs are counted per edge and end in needs-human (`kinby:src/kinby/hub/runs.py:1632-1676`).
- A restart, a lost connection or a subscription rate limit never costs an attempt (`kinby:src/kinby/hub/runs.py:1040-1085`, `:542-584`).
- Versions are git commits and a run keeps the one it started on (`kinby:src/kinby/hub/factory_versions.py:33-60`).

The shipped software factory takes a labelled issue through ticket trust check, implement, checks, publish, babysit and assess, to a `merge-ready` label, and never merges (`kinby:src/kinby/factories/shipped/software/factory.yaml`, `tools/github.py:248-355`). It builds kinby.

Its limits are plain. One factory ships. A `course` factory is named in ADR 0125 and absent from the repo. Intake is GitHub in practice. Writing a new factory means writing Python.

**OpenBot workflow.** A visual dataflow graph in SQLite. Twelve node kinds including trigger, agent, llm, image, condition, approval and output, three port types, eight trigger types (`openbot:packages/contracts/src/ipc-workflows.ts:12-49`). Independent branches run in parallel and several inputs form a join (`openbot:src/backend/workflows/workflow-walk.ts:100-145`). An agent node is a mailbox handoff to an existing persona agent, and its output is the last answer of that agent's turn (`openbot:src/backend/workflows/workflows.ts:508-548`, `:577-622`). Conditions can be deterministic expressions over typed answers with no model call (`workflows.ts:1214-1230`). There is a canvas of 61 UI files, and agents can build and run workflows by tool.

What it lacks is everything that makes kinby's factory trustworthy: no per-run checkout (`worktree` appears in the backend only in `opencode-config.ts`), no verification of what a step did, no automatic retry, no cap on loop passes, no run budget. Its ten GitHub actions include comment, label, review and close, and no push, pull request or merge (`openbot:packages/contracts/src/ipc-workflow-github.ts:24-35`). Workflows are about five weeks old and changed format 20 times in four (`openbot:plans/013-workflows-typed-portable-future-proof.md:25-27`).

**Agent teams.** OpenBot has a whole layer kinby has no counterpart for. A mailbox carries every agent-to-agent message, with fan-out and a join that waits for all replies (`openbot:src/backend/mailbox-store.ts:2093-2100`). Shared channels have a lead and task owners, with caps of 2 active assignments per channel and 8 per request (`openbot:packages/contracts/src/ipc-chat-channels.ts:13-14`, `openbot:src/backend/channel-service.ts:3455-3471`). An agent can interrupt only the work it delegated (`openbot:src/backend/agent/agent-interrupt-tool.ts:63-102`). Most loop prevention there is prompt policy, not mechanism.

**Verdict.** For unattended software delivery kinby is well ahead and it is not close. For general automation OpenBot is ahead by a wide margin: "when a Discord mention arrives, classify it, ask me, then post" is a few minutes of drawing there and a small programming project here. For agents working together live, OpenBot wins by default.

## Routines and proactive behaviour

Both have the same thing: a saved prompt that a schedule or a signed webhook turns into a turn.

**kinby.** A routine is a file, `routines/<name>/ROUTINE.md`, with an optional `run.py` code step that can end the turn as no work without a model call (`kinby:src/kinby/plugins/routines.py:25-48`, `kinby:src/kinby/core/turn_runner.py:1244-1258`). Each firing opens a fresh thread. The approval model is real: a per-routine mode, routine grants recorded from "Always allow in this routine", grants cleared on any edit, a parked routine holding only its own thread, and automatic disable after ten failures in a row (`kinby:src/kinby/core/turn_runner.py:802-828`, `kinby:src/kinby/core/scheduler.py:458-507`). Accepted signal deliveries are events, so every one fires after a restart. The agent proposing routines exists in code, as the weekly reflection stage writing through `routine_write` under approval (`kinby:src/kinby/instance/init.py:54-60`). Its quality is unproven.

Two gaps against the README thesis. There is no `destination` field: the agent calls `notify` and the hub sends to every channel (`kinby:src/kinby/plugins/notify.py:50-73`). And reminders are decided, not built on main. ADR 0136 landed, issues #1556 to #1560 are in flight on `agent/` branches, and no `reminder` identifier exists in `src/kinby` Python at `555e897`.

**OpenBot.** Routines are rows, with nine schedule kinds including `once` (its reminder), a timezone per routine, a missed-run policy, and a choice of main chat or a side thread (`openbot:packages/contracts/src/ipc-routines.ts:7-30`, `openbot:src/backend/routine-store.ts:95-104`). Webhook signatures cover `timestamp.id.body` with a five-minute window and also accept Standard Webhooks (`openbot:src/main/webhook-security.ts:41-88`). Triggers filter by event type and JSON pointer with no code (`openbot:src/backend/webhook-trigger.ts:21-63`). A hosted relay gives a desktop behind NAT a public URL. Results can go to one named place with retries (`openbot:src/backend/routine-results/routine-results.ts:21-23`). `await_event` parks a user request until a later run wakes it (`openbot:src/backend/agent-waits/agent-waits.ts:126-187`).

OpenBot has nothing that bounds an unattended run. There is no per-routine mode, no grant, and a failed routine stays on forever (`openbot:src/backend/agent/openbot-tool-router.ts:2333-2338`). The guards are prompt sentences (`openbot:src/backend/agent/delivery-content.ts:546-577`). A recurring routine missed while the laptop was closed is skipped by default (`openbot:src/backend/routine-store.ts:744-787`). I found no feature that proposes routines.

**Verdict.** OpenBot is ahead as a product: more schedule kinds, timezones, one-shots, filters, replay protection, a calendar. kinby is ahead on the part its thesis names, which is what an unattended run may do. For a webhook routine, where the payload is text an attacker can shape, that difference is material. kinby's signals sign the body only, with no timestamp, so they have no replay window (`kinby:src/kinby/plugins/routines.py:85-94`).

## Tools, skills, MCP and the browser

**kinby** has about 60 built-in tools behind one `Tool` type (`kinby:src/kinby/plugins/tools.py:126-155`). Every tool has a state (loaded, searchable, off) the user sets. Tool search is BM25 over three fixed tools, and `call_tool` is rewritten into the real call so the gate judges the real tool (`kinby:src/kinby/plugins/tool_search.py:53-86`). Code mode runs the model's Python in Monty with each tool call brokered through the gate (`kinby:src/kinby/plugins/code_mode.py:23-74`). Authored tools run in a child process and count as writes until the user marks them read-only (`kinby:src/kinby/plugins/authored.py:47-128`). Views are durable pages in a no-network sandbox. The browser is hub-driven Playwright, a fresh context per turn behind an egress proxy that refuses private addresses, about 1,600 lines (`kinby:src/kinby/hub/playwright_browser.py:193-250`, `kinby:src/kinby/hub/browser_service.py:1-27`).

**OpenBot** has about 120 `openbot.*` tools plus 35 browser tools (a grep count, approximate). It also has tool search: 18 tools go direct and the rest sit behind `tool_search`, `tool_describe`, `tool_call`, with the top three hits already carrying their schema (`openbot:src/backend/agent/tool-catalog.ts:24-49`, `:114-137`). Its browser is embedded Electron Chromium over CDP, about 17,000 lines: persistent tabs and profiles, a QuickJS `run_script`, recording, cookie-banner rejection, bot-check handling, card fill, three password managers (`openbot:src/backend/browser-tools.ts:211-596`, `openbot:src/backend/browser-script.ts:1-24`). It adds computer use through the `cua-driver` binary (`openbot:src/main/cua-driver-runtime.ts:217-226`), image and video generation on credits, shared SQL tables, a CRM, voice, hosted static sites, and inline `html_render` with an `html_preview` that lets the agent see a screenshot of its own page.

The marketplace needs one correction to its headline number. The plugin catalogue has 257 entries, and every one is a single MCP server with zero skills: 249 HTTP, 8 stdio, 228 with browser sign-in (counted from `openbot:marketplace/plugin-catalog/plugins/*/plugin.json`). It is a curated directory of remote MCP endpoints with one-click OAuth. A separate catalogue holds 40 skills and 29 agents.

In two mechanisms OpenBot's design is better than kinby's, apart from being bigger:

- MCP OAuth. OpenBot's agent never holds a token. It gets a loopback route with an HMAC bearer valid for one route and one agent, and the proxy injects the real token upstream (`openbot:src/backend/mcp-oauth-proxy.ts:312`, `:383`). kinby's hub keeps the refresh token but hands the instance the access token (`kinby:src/kinby/plugins/mcp_connection.py:88-135`).
- `html_preview`. kinby's ADR 0131 lists "the agent seeing its own view" as deferred.

**Verdict.** OpenBot has perhaps three to five times the implemented capability here. kinby has the better tool model, and OpenBot cannot copy most of it without owning the loop: its file and shell tools belong to the CLI, MCP tools sit outside its own search, and its code mode is browser-only.

## Approvals, sandboxing and secrets

**kinby's gate** is one ordered function (`kinby:src/kinby/core/gate.py:52-142`). Hub writes always ask. A denylist of three shipped patterns holds even in full-access (`kinby:src/kinby/instance/permissions.py:22-26`). A hand-written shell-read parser allows 26 programs with arguments resolved inside the workspace (`kinby:src/kinby/core/shell_reads.py`). Web reads are allowed for a seen URL and treated as a write for one the model built. The default mode is `ask`. An approval parks the turn in its graph checkpoint, survives a restart, has no deadline, and can be answered four ways including deny with a reason (`kinby:src/kinby/core/turn_runner.py:1757-1803`). The hub records each approval it relayed and requires one it saw approved before a home-instance write (`kinby:src/kinby/hub/approvals.py:84-93`).

**OpenBot's default** is `DEFAULT_AGENT_ACCESS = "full"` and `defaultAutoApprove: true` (`openbot:packages/contracts/src/ipc-agents.ts:36`, `openbot:packages/contracts/src/ipc-approvals.ts:78-81`). The host answers every provider approval `accept` before a person sees it (`openbot:src/backend/agent/attention-registry.ts:1263-1267`). Two stricter levels exist per agent, "Ask first" and "Workspace only", and both are opt-in. Workspace only confines writes and nothing else: reads of the home directory and all network stay open (`openbot:src/backend/agent/workspace-sandbox.ts:191`). OpenBot's own confinement is a macOS Seatbelt profile, `(allow default)(deny file-write*)`, and other platforms throw (`openbot:src/backend/process-confinement.ts:497-557`). Pending approvals live in an in-memory map. There is no command classifier, no denylist and no seen-URL rule. Its README still says `approvalPolicy: never`, which the code no longer sends, and the agent that looked could not find the first-launch consent screen the README mentions.

So a prompt-injected page in a default OpenBot install can read `~/.ssh` and post it, on the user's own machine.

**Where kinby is weak.** The container is the hard wall and it is a default Docker container. `containers.create` passes no user, no `cap_drop`, no seccomp profile and no limits (`kinby:src/kinby/hub/docker.py:181-204`), the Dockerfile has no `USER`, egress is open, and the hub mounts the Docker socket (`kinby:compose.hub.yaml:35-37`). OpenBot's Docker image runs as uid 1000 under a default-deny seccomp profile (`openbot:docker/Dockerfile:24`, `:41`, `openbot:docker/seccomp.json:2`). The factory, where most real work happens, bypasses the gate: Codex runs with `--dangerously-bypass-approvals-and-sandbox` (`kinby:src/kinby/core/coding_clients.py:294`). In that mode kinby and OpenBot's full access differ only by that unhardened container. kinby also has no secret redaction, and the agent can print its own `.env`, control token included.

**Where OpenBot is ahead.** A process-wide registry of every secret value in raw, JSON-escaped and URI-encoded forms, plus token-shape patterns, scrubbing logs and model-bound text (`openbot:packages/logging/src/index.ts:16-23`, `:70-99`). OS-keychain encryption (`openbot:src/main/secret-storage-cipher.ts`). A mid-turn secret form the model never sees. Owner, admin and member roles with per-agent access, scrypt and a login rate limit.

**Verdict.** Stopping the agent, kinby is ahead by a lot, and OpenBot cannot build this gate without owning the loop. Around the agent, OpenBot is ahead, and for redaction and container hardening kinby has no excuse of scope.

## The hub, deployment, clients and channels

**kinby.** Caddy, one hub process holding a SQLite registry, and one labelled container per instance on a private network (`kinby:compose.hub.yaml:5-75`). Lifecycle is the strongest engineering in this area: create, update, remove, restore, delete, adopt and image preparation are tracked operations, and recovery reports and never guesses. Clients are a web app, a REPL and a CLI. No vendor service is involved anywhere.

Channels are the surprise. Telegram and Discord receive free text and use it for one thing, matching the pairing code. Everything else is dropped, and only a button press from the paired user is taken (`kinby:src/kinby/hub/channels.py:286-298`). Email is send-only (`kinby:src/kinby/hub/email.py:23-73`). kinby cannot start a conversation from a chat app. There is no native app, no push and no NAT traversal. First run is clone, domain, `docker compose up --build`, and copy a token from the logs.

**OpenBot.** The desktop app is the host. Remote clients reach its Team API over WebRTC data channels, with tickets signed by a Cloudflare Worker and rendezvous through OpenBot's Signal service and coturn (`openbot:packages/team-client/src/remote-peer.ts:359`, `openbot:remote/api/src/tokens.ts:627-639`). It ships desktop apps for three systems, iOS and Android, a browser client, a Chrome extension, a headless Linux server, a Docker image and managed hosting, in 15 languages. Chat is two-way in Slack, Discord, Telegram and WhatsApp, each with an orchestrator agent. It has accounts, invitations, roles and seat licensing. First run is download and open.

The price is a vendor in the path. Telegram and Discord use one OpenBot bot whose token lives only in the Signal service, so every answer transits it (`openbot:remote/api/src/telegram.ts:86-110`, `openbot:src/main/signal-ingress.ts:1144-1154`). The account service defaults to `api.openbot.run` (`openbot:src/main/account-service-access.ts:45-49`). The vendor can mark a version as required (`openbot:src/main/required-update.ts:9-21`). Self-hosting the control plane needs Cloudflare Workers, D1, R2, a coturn box and SMTP, and loses the browser client, Slack, the Telegram bot and hosted servers (`openbot:docs/self-hosting.md:14-25`, doc only). OpenBot's own word for itself is "local-first", which is accurate. Only the local desktop app and WhatsApp work with no OpenBot cloud.

**Verdict.** OpenBot is far ahead on reach and is the only one with multi-user. kinby's "self-hosted, yours" holds literally and OpenBot's does not.

## Where kinby wins

- A gate over every tool call, asking by default, with durable approvals, a ceiling, shell-read analysis, the seen-URL rule and routine grants. OpenBot's default is unasked full access to the user's machine.
- The software factory: run worktrees, results read from the world, counted send-backs, needs-human, babysitting, attempts that survive restarts. OpenBot cannot open a pull request from a workflow.
- Memory design: episodes of agent work, cited facts, append-only supersession, tombstones, the learning review, exact cost, evals with a control arm.
- Hard budgets and exact per-call cost. OpenBot has no spend ceiling.
- An immutable, replayable transcript with gap-free resume, and workspace snapshots with revert.
- Authored tools, code mode over every tool, user-set tool states, durable sandboxed views.
- Container isolation per teammate and tracked lifecycle operations.
- Apache-2.0 and no vendor service. A company can adopt, fork and host kinby. With OpenBot it must buy seats.
- 136 ADRs and a ubiquitous language. One person can hold the system in their head.

## Where OpenBot wins

- Reach: desktop, iOS, Android, browser, extension, two-way Slack, Discord, Telegram, WhatsApp, 15 languages, double-click install, auto-update.
- Economics: it runs on the subscriptions people already pay for, across about eighteen agent CLIs, with backup models and account pools.
- The turn experience: queueing, steering, requeue on provider error, usage-limit holds.
- Memory that reaches the model: an always-in-context tier, prompted BM25 search, a background review, automatic skill learning.
- Conversation features: side threads, branches, pins, deletes, paged history.
- General automation: a parallel visual graph with eight trigger types and a canvas.
- Agents working together: mailbox, channels, delegation.
- Capability breadth: a much deeper browser, computer use, media, data tables, voice, a 257-entry MCP directory with one-click sign-in.
- Routine ergonomics: one-shots, per-routine timezones, declarative webhook filters, replay-protected signatures.
- Multi-user: roles, per-agent access, shared channels.
- Around the agent: secret redaction, OS keychain, a hardened non-root image.
- Persistence discipline: frozen migrations and idempotent commands.
- Throughput, users and distribution: 124 releases, 12,300 stars, a pricing page.

## What kinby must do to differentiate

Matching OpenBot feature for feature is not possible for one person against that throughput, and it would discard what kinby has. The recommendations below make kinby's existing lead true in practice and say it plainly. They are ranked.

1. **Make memory reach the model in an ordinary chat.** This is the thesis and today it works in the eval and not in a default instance. Ship the search-first line and a save-preferences line in the kinby preamble. Add an always-in-context tier of facts under a byte budget. Replace substring counting with FTS5 over the files, which stay the source of truth. Give user-stated preferences a single-statement path, since the two-episode rule suits lessons from work and is wrong for "I am vegetarian". Bears on #516 and #1554.

2. **Prove memory with numbers, and publish them.** Run the dreaming and learning suites that say "Not run yet". Add a case for the stated-preference trace above. Track recall share on the playground hub so another zero like ADR 0134's shows within a day. OpenBot has no behaviour evals, so this is the one claim it cannot answer quickly. Bears on #1553 and #93.

3. **Harden the container before claiming safety.** Non-root user, dropped capabilities, a seccomp profile, `no-new-privileges`, resource limits. Add a secret-value registry that redacts tool results, transcripts and logs. Without these, "kinby is the safe one" is true of the gate and false of the factory, which runs ungated in a root container with open egress.

4. **Position on what OpenBot structurally cannot do.** Its agent runs unasked on the user's machine, it cannot verify or budget what the CLI does, its license forbids work use without payment, and its remote paths run through its servers. kinby's pitch should be the agent whose actions are gated, whose memory can be inspected and traced to its evidence, and whose every byte is on a box you own under Apache-2.0. Fix the README first: its Status section still says "the agent loop comes later", and the thesis line promises a `destination` field and a graph the code does not have.

5. **Let the user talk to kinby from a chat app.** The hub already receives the text and throws it away. Route a paired user's free text to the home instance and post the answer back. Single user plus own bot token means no relay and no orchestrator. This closes the most visible gap for the least work.

6. **Stop refusing messages.** Queue a message sent to a busy thread and batch it into the next turn. Add an ordered backup-model list with requeue when a failed turn had done nothing. Add a client request id on `thread.turn.start`.

7. **Decide the subscription question deliberately.** Metered API pricing against "use the plan you have" is kinby's largest cost disadvantage. The route is driving `codex app-server` or the Claude Agent SDK as a live session. It is also the route to OpenBot's maintenance burden and it would move the main loop out from under the gate. Keeping the own loop is the differentiator, so the likely answer is a live coding client for delegated work only. Write the ADR either way.

8. **Ship a second, non-software factory.** The schema is general and the repository proves it only on software. The `course` factory from ADR 0125 would do. Bears on #1389 and #590.

9. **Cut install friction.** Publish a hub image, replace "read the token from the logs" with a one-time claim, and document a tunnel recipe for a box behind NAT. Add Web Push from the hub, which needs no vendor relay.

10. **Do not chase** the canvas, native apps, a marketplace, multi-user, computer use or media generation. Each is months, none is the thesis, and OpenBot will stay ahead on all of them.

## Worth adopting from OpenBot

Ideas only. The license rules out code.

Memory:

- Essential tier under a byte budget, with the user's choice locked against the agent, delivered as a delta to keep the prompt cache (`openbot:src/backend/agent-memory-store.ts:191-251`, `openbot:src/backend/agent/developer-instructions.ts:296-314`). Maps to a flag on a Fact.
- Memory writes shown in the thread with before and after text, in place of an approval per `remember` (`openbot:src/backend/agent/memory-changes-message.ts:12-37`).
- Skill learning from three named signals with the shrink guard (`openbot:src/backend/agent/skill-learning.ts:34-45`). Faster than a weekly Reflection.
- Site-scoped memory riding on browser snapshots (`openbot:src/backend/agent-memory-store.ts:125-143`).

Runtime and threads:

- Cache-expiry compaction of an idle thread above a size floor (`openbot:src/backend/agent/cache-expiry-compaction.ts`). kinby already marks cache prefixes.
- Boot reconciliation of open turns (`openbot:src/backend/agent/boot-recovery.ts:431-481`), which would also settle the mid-flight crash question.
- A migration runner for `instance.sqlite`: contiguous versions, one transaction with the marker, refuse a newer database (`openbot:src/backend/openbot-database-schema.ts:28-65`).
- One `message.completed` event with the text, and deltas kept live-only (`openbot:packages/contracts/src/ipc-agent-events.ts:106-115`).
- Branch from a turn. kinby could do it better, because it has the before-snapshot and can restore files too.

Routines, bearing on #119 and #1555 to #1560:

- A missed policy per routine, and telling the next run what was skipped (`openbot:src/backend/routine-store.ts:744-787`, `openbot:src/backend/agent/delivery-content.ts:562`).
- Timestamp in the signed bytes with a skew window, and Standard Webhooks as a third auth kind for Signals (`openbot:src/main/webhook-security.ts:41-88`).
- Declarative event-type and JSON-pointer filters where a Code step is more than the job needs (`openbot:src/backend/webhook-trigger.ts:21-63`).
- Start retries at 5, 15 and 30 minutes before a failure counts toward the Failure policy (`openbot:src/backend/agent/routine-start-retry.ts:3`).
- `await_event`, a request parked on a note and woken by a later run, which fits the Wake vocabulary (`openbot:src/backend/agent-waits/agent-waits.ts:126-187`).

Factories, bearing on #657 and #590:

- Deterministic `check` expressions over run values, to replace one-line code steps (`openbot:src/backend/workflows/workflows.ts:1214-1228`).
- A typed answer tool for agent steps with one in-turn correction, for kinby-engine steps with no repository to inspect (`workflows.ts:577-608`).
- Per-item concurrency in place of one step per workbench. Run worktrees already isolate runs (`workflows.ts:1950-1971`).
- Self-echo and chain guards on Intake, to protect user-written factories (`workflows.ts:2002-2018`).
- "Only from a person's own message" as a condition on tools that change a factory (`openbot:src/backend/agent/openbot-tool-router.ts:3298`).

Tools and security:

- A token-free MCP path, with the hub proxying the connection so the instance holds only a route credential (`openbot:src/backend/mcp-oauth-proxy.ts`). Tightens ADR 0128.
- `html_preview` for Views: render off-screen in the browser service and return a screenshot and console errors (`openbot:src/main/chat-visual-preview.ts`). Closes the item ADR 0131 deferred.
- Search results that carry the schema for the top hits (`openbot:src/backend/agent/tool-catalog.ts:114-115`).
- A mid-turn secret form the model never sees (`openbot:docs/architecture/skills-and-plugins.md:140-155`, doc only).
- Protected paths inside the workspace, such as `.claude`, `.codex`, `.mcp.json` and `.github/hooks`, for `auto` mode and factory runs (`openbot:src/backend/process-confinement.ts:427-455`).
- Registrable-domain matching with a per-site `exact` or `never` switch for Vault entries (`openbot:src/backend/password-vault.ts:65-77`).
- Missing browser actions: hover, drag, checkbox, dialogs, multi-field fill, cookie-banner rejection (`openbot:src/backend/browser-tools.ts:459-596`, `openbot:src/backend/browser-consent.ts:10-30`).

## What was not determined

- What closes a kinby turn that was running when the process died. Two agents looked and found only the parked-turn path.
- OpenBot's real usage, revenue and paying seats. Stars and bot-filed issues are the only proxies.
- OpenBot's first-launch consent for full access. The agent searched five names and found only a terms notice.
- How each of OpenBot's providers behaves at "Ask first". Codex was verified in code and the rest come from docs.
- DST handling on both sides, in `cronsim` and in OpenBot's own schedule stepping.
- OpenBot's relay, hosted servers, billing Worker and Team API negotiation were read through docs. Those claims are marked.
- The quality of kinby's reflection proposals and of OpenBot's memory review. Neither has a live-model eval.
- Exact OpenBot tool counts are grep counts, and some OpenBot line numbers may be off by a line or two where an agent read concatenated output.
- Pricing and commercial-license terms came from openbot.run through a summarising fetch, so the wording was not checked against the page source.
