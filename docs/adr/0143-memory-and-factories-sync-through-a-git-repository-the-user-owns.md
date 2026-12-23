# Memory and factories sync through a git repository the user owns

With one hub per machine ([ADR 0142](0142-kinby-is-a-software-factory-and-the-teammate-goes.md)), a lesson learned on one machine has to reach the others. Memory lives in an instance today, and [ADR 0134](0134-workbench-agent-steps-pull-owner-memory-through-the-hub.md) relays every read to that instance while it runs.

Memory suits copying. Each node is one markdown file with a unique ID, and kinby does not rewrite its text. Forgetting adds a tombstone to the file. Two machines that add nodes never touch the same file.

## Decision

- **Every machine holds a full copy of memory, and the copies meet in a sync repository**, a private git repository the user owns. A hub pulls before a run and pushes after a recap. Reads are local. A machine that cannot reach the repository runs with the copy it has and pushes later.
- **Markdown files are the permanent copy.** Each hub builds its own SQLite full-text index from them and never syncs it.
- **A tombstone always wins a merge.**
- **One hub consolidates and prunes**, the consolidating hub. Two would write the same fact twice, and a prune leaves no tombstone, so only one hub may decide it.
- **A node is marked with its code repository**, such as `jorgesolerrr/kinby`, instead of its workbench. A run finds the nodes of its repository and the unmarked ones, on any machine and from any factory. Copying alone would not do this: the file would arrive, and the search would still skip it for naming another machine's workbench.
- **Factories sync through the same repository, but each machine asks before it takes a change.** A factory holds code that runs beside the user's secrets, so a change to it is a change to what a machine executes. The versions of [ADR 0130](0130-a-factory-keeps-its-versions-in-git-and-a-run-keeps-the-one-it-started-on.md) stay.
- **Secrets and run history never sync.**
- **Recaps and consolidation run on a coding client with a cheap model** by default, so a new user needs no API key. An API key stays an option, and the user can name another model.
- **Consolidation is the only dreaming stage left.** Reflection goes. A **memory report**, computed without a model, replaces the learning review. The user can export it, and nothing is sent unless they do.

This replaces the owner relay of ADR 0134, and the workbench marks of ADRs 0125 and [0135](0135-consolidation-supersedes-facts-frames-by-workbench-and-uses-recap-model.md). It narrows the stages of [ADR 0099](0099-dreaming-runs-in-stages-as-routines-whose-body-is-the-lens.md).

## Considered options

- **One memory home that every other machine reads through.** Rejected. Memory would be missing whenever that machine is off, and a laptop is off often.
- **Hubs that sync directly with each other.** Rejected. A laptop and a server would have to be online together.
- **A sync service we host.** Rejected. Every user's lessons would pass through a server one maintainer runs.
- **A synced SQLite database, such as Turso Sync or cr-sqlite.** Rejected. The comparisons we found call both beta, and in Turso Sync the last push overwrites the other.
- **A hosted Postgres.** Rejected. It adds a server to every install and does not work offline.
- **A vector or graph database.** Rejected for now. In [our lesson eval](../../evals/memory/RESULTS.md), on the three cases memory decides, agent search over the text index and pre-search over embeddings each followed the lesson in 34 of 36 samples. The index can change later without touching the files.

## Consequences

- The user's git host holds their lessons, and a pruned or forgotten node stays in the repository's history.
- What a node says matters more than where it is stored. In [VibeMemBench](https://arxiv.org/pdf/2609.23570), 11 of 12 pairings of a model and an existing memory system did no better than no memory, mostly because of the stored record itself. In [MemDev-Bench](https://arxiv.org/pdf/2610.27524), agents broke tasks they could solve by reusing a memory without checking that it still applied. We will test a lesson with fixed fields against today's prose: symptom, root cause, fix, when it applies, and the commit it was learned at. It ships only if it does better.
