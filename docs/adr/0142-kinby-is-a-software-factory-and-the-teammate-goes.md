# kinby is a software factory, and the teammate goes

kinby started as a personal AI teammate, and factories were one thing it could do. Factories are now the part in daily use. The `software` and `pr-reviewer` lines have run more than 550 times, while other products cover the personal assistant with more people behind them. [ADR 0125](0125-a-factory-runs-on-a-workbench-and-an-instance-owns-its-lines.md) had already moved a factory's steps out of instances, because those instances were teammates nobody talked to.

## Decision

- **kinby runs software factories.** Coding agents run a fixed sequence of steps on the user's own machines, and later runs learn from earlier ones. The work is code only. The factory format stays general, so other work can come back later.
- **The teammate goes.** Chat, instances, the home instance, personas, routines, views, the browser service and its vault are removed. The user works from the app and the CLI, and edits factories with their own coding agent and a skill kinby ships.
- **Every agent step runs a coding client**, `claude`, `codex` or `agy`, under the user's own sign-in. The kinby engine, its tools and the gate over tool calls are removed. A factory's approval steps stay.
- **Docker is required on every machine, laptops included.** Coding clients run with their own permission checks off, so without the gate the container is the only boundary around them.
- **Each machine runs its own hub**, with its own lines and runs, and works while the others are offline. A client connects to several hubs. A line lives on one hub, and a client refuses to set up the same factory on the same repository twice across the hubs it can see.
- **kinby stays single-user**: one person, many machines.
- **Pull requests, reviews and checks are GitHub only** for the first release.
- **The cut happens in this repository.** The tag `teammate-final` marks the last teammate version. `main` then deletes the teammate, and existing lines run on the tagged version until the new one can take them over. The `course` and `reading-brief` factories, the only users of the kinby engine, retire with it.

This changes the direction of the project, so many earlier ADRs describe parts that are going: instances, threads, turns, routines, the gate, tools, views and the browser. Each stays true of the tagged version, and of `main` until its code is deleted.

## Considered options

- **Keep one built-in assistant to set up lines and edit factories.** Rejected. It would keep threads, turns, tools and the gate, which are most of the core, for work a coding agent and an app already do.
- **Keep any kind of work in scope.** Rejected. Only the two factories above need it. On their current lines, `course` has never run and `reading-brief` has run once.
- **One central hub with other machines as workers.** Rejected. Every machine would stop when the central one is offline, and someone with only a laptop would run a different setup from everyone else.
- **Failover or load balancing between machines.** Rejected for now. Two hubs that take the same ticket open two pull requests, and preventing that needs coordination nobody has asked for.
- **Run without Docker on a laptop.** Rejected. Installing would be easier, but an unattended agent would have the user's whole home directory.
- **A new repository, or hiding the teammate and deleting it later.** Rejected. The first loses the history and issues. The second keeps every change paying for code nobody uses.

## Consequences

- kinby depends on what the coding clients' vendors allow under a subscription. Anthropic refuses subscription sign-ins in third-party clients, so kinby only ever runs the vendor's own CLI. The fallback of [ADR 0138](0138-an-agent-step-falls-back-to-a-second-coding-client-when-its-plan-limit-stops-it.md) and API keys stay as ways out.
- Memory and intake live in the owner instance today and need a new home. See [ADR 0143](0143-memory-and-factories-sync-through-a-git-repository-the-user-owns.md) and [ADR 0144](0144-the-hub-owns-lines-and-fires-intake-from-ticket-sources.md).
- Personal memory held by the user's instances is not migrated. Memory marked with a software workbench is.
