# Roadmap

kinby is becoming a self-hosted software factory: your coding agents run fixed steps on your own machines, and learn from every run. [ADR 0142](adr/0142-kinby-is-a-software-factory-and-the-teammate-goes.md) has the reasons. This page lists what is left before the first public release, in order.

| Step | Done when |
|---|---|
| 1. Record the pivot | The README, the glossary, the ADRs and this page say what kinby is now. |
| 2. Cut the teammate | A line runs from ticket to pull request with no instance behind it, and the instance code is gone. |
| 3. Ticket sources | The same `software` factory takes work from GitHub Issues, Linear and a task typed into the app. |
| 4. Synced memory and factories | A run on one machine finds a lesson learned on another. |
| 5. Install and pairing | One command and one pairing code turn a fresh server into a machine the app can use. |
| 6. Desktop app | Someone with no server runs their first factory on their laptop from the app alone. |
| 7. Launch | The three conditions under step 7 hold. |

## 1. Record the pivot

Done with this page. The version before the cut is tagged `teammate-final`.

## 2. Cut the teammate

The hub takes over what the owner instance does for a line: memory, intake and run stops. Then chat, instances, personas, routines, the kinby engine, the gate, views and the browser service go, with their terms in `CONTEXT.md`. Decided in [ADR 0142](adr/0142-kinby-is-a-software-factory-and-the-teammate-goes.md) and [ADR 0144](adr/0144-the-hub-owns-lines-and-fires-intake-from-ticket-sources.md).

- Recaps and consolidation move to a coding client with a cheap model.
- Memory marked with the three software workbenches moves to the hub. Personal memory stays in a backup.
- The zero-recall notice stops counting intake, which never recalls anything.
- The package description and the repository's description on GitHub change with the code.

Still to decide here:

- Whether a workbench's coding clients keep the MCP servers the hub proxies today.
- What happens to standing facts, which today need a quote from a chat.

## 3. Ticket sources

Decided in [ADR 0144](adr/0144-the-hub-owns-lines-and-fires-intake-from-ticket-sources.md).

## 4. Synced memory and factories

Decided in [ADR 0143](adr/0143-memory-and-factories-sync-through-a-git-repository-the-user-owns.md). This step also tests a lesson with fixed fields against today's prose, runs the memory eval suites that have no results yet, and builds the memory report.

## 5. Install and pairing

The app reaches a machine over the local network or the user's own Tailscale. We host no relay. [#1579](https://github.com/jorgesolerrr/kinby/issues/1579) has the open questions on a published hub image and first sign-in.

## 6. Desktop app

For Linux, macOS and Windows. It starts with a new UI and UX designed around factories, instead of today's web app in a window. It shows every machine and the runs of all of them, sends native notifications, and can install a hub on the computer it runs on. Hubs keep serving a web version, so a phone still works.

## 7. Launch

Covers the first-run path, the shipped factories (`software` and `pr-reviewer`), the docs and a security pass. We announce when:

- someone other than the maintainer goes from download to a first pull request without help
- the maintainer's three software lines have run on the new version for two weeks
- a user can export the memory report

[#1578](https://github.com/jorgesolerrr/kinby/issues/1578) covers what we tell users about subscriptions, and [#1580](https://github.com/jorgesolerrr/kinby/issues/1580) checks the README against the code. [#1576](https://github.com/jorgesolerrr/kinby/issues/1576), on the factory language, is open and has no step yet.

## After launch

- Turn a lesson that keeps proving useful into a pull request to that repository's `AGENTS.md` or docs.
- Jira as a ticket source.
- GitLab for pull requests, reviews and checks.
