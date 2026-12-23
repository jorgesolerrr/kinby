# The hub owns lines and fires intake, and tickets come from a ticket source

A line belongs to an instance today, and a routine of that instance fires its intake. [ADR 0075](0075-factories-are-hub-run-and-own-their-runs-state.md) chose this so the hub needed no scheduler or signal receiver of its own. Without instances ([ADR 0142](0142-kinby-is-a-software-factory-and-the-teammate-goes.md)) there is no routine to fire it.

The `software` factory also takes tickets from GitHub Issues only. Its scan, its reading of a ticket and its reports back are written against GitHub, and its work item is a GitHub issue number.

## Decision

- **A line belongs to its hub.** Lines have no owner.
- **The hub fires intake itself**, with a small scheduler and its own webhook receiver. A schedule is the default, since a laptop has no public address. Webhooks are optional and make a line react sooner.
- **Tickets come from a ticket source.** A source lists the tickets that are ready, reads one, reports back on it, and may accept webhooks. The user picks it when they set up the line, so one `software` factory works with any source.
- **kinby ships three sources**: GitHub Issues, Linear, and tasks typed into the app. The last one lets a new user try a factory with no tracker. Users add their own as a Python file.
- **A factory that takes something other than tickets keeps its own intake.** `pr-reviewer` takes pull requests.
- **A ticket source is separate from where the code lives.** Pull requests, reviews and checks stay with GitHub.

This supersedes the parts of ADR 0075 and [ADR 0125](0125-a-factory-runs-on-a-workbench-and-an-instance-owns-its-lines.md) that keep triggers in routines and give a line an owning instance.

## Considered options

- **A `software` factory per tracker.** Rejected. The steps after the ticket are the same, so every fix would be made once per tracker.
- **The factory declares its ticket source.** Rejected. A factory names nothing that belongs to one repository, and the tracker does.
- **Webhooks only.** Rejected. A laptop would need a tunnel before its first run.
- **One adapter for tickets and code together.** Rejected. Many teams keep tickets in Linear and code on GitHub.

## Consequences

- A work item needs an identity that is not a GitHub issue number, and branch names are built from it.
- What the `software` factory reads from GitHub beyond the ticket, such as open blockers, may not exist in every source. A source has to be able to say it has none.
