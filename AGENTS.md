# kinby

An open-source, self-hosted software factory. Coding agents run fixed steps on the user's own machines, and learn from every run. Single-user.

kinby began as a personal AI teammate, and that code is being removed (ADR 0142). `docs/ROADMAP.md` has the order. Build nothing new on a term `CONTEXT.md` lists as retiring.

Thesis and status live in `README.md`. Vocabulary lives in `CONTEXT.md`, the project's ubiquitous language. Name things with its terms. When a new concept needs a name, add it there first.

## Jorge's note

I'm a passionate programmer who likes complex things done in a simple way. That doesn't mean I like mess and lazy code. That means you don't need to overengineer everything, or add machinery just because it's nice or impressive. The idea always is: understand the requirements, and construct the optimal approach using our coding standards.

## How to work here

- **Code.** Lean and pythonic: approach, book, PEP 8, Protocol, Callable, tests, type checking, and lint live in `CODING-STANDARD.md`. `bun run check` passes before any commit: `ruff check`, `ruff format`, `ty check`, then `pytest -n auto` across every core, then each workspace's `tsc -b`, oxlint, oxfmt, and `vitest run`, then knip. It stops at the first failure. The halves run one after the other: next to pytest on every core, vitest's tests time out. A software factory session is the exception: it runs the tests that cover its change and the fast checks, commits, and leaves the gate to the factory's `checks` step.
- **The gate runs on Linux.** The runtime and hub locks use `fcntl`, so pytest cannot import them on Windows. On Windows, run the gate with `bun run check:linux`, which copies the checkout into the Docker image from `docker/check.Dockerfile` and runs `bun run check` there. Tests run about three times slower on the Windows bind mount, so never run them on it. The other way is WSL with its own environment, `UV_PROJECT_ENVIRONMENT=.venv-linux`. The shared `.venv` belongs to Windows: never install into it or touch it from WSL. `bun run dev` works on any platform.
- **Pre-commit hook.** Hooks live in `.githooks`; the pre-commit runs ruff, oxlint and oxfmt only. Enable it in a fresh clone with `git config core.hooksPath .githooks`.
- **Docs go straight to main.** Commit changes to docs, ADRs and `CONTEXT.md` on main and push them, without a PR.
- **Web UI.** The web app lives in `apps/web` and is built from shadcn/ui (Base UI, style `luma`). Use the `shadcn` skill for UI work there. Add components with `bunx --bun shadcn@latest add` from `apps/web` and never hand-write one the registry has. Before adding or reinstalling one, read `apps/web/src/components/ui/LOCAL-EDITS.md`: a reinstall overwrites the kit's local edits. Fix every `shadcn/*` lint error with a variant or a theme token, not by disabling the rule.
- **Browser testing.** Any browser testing follows the Browser section of `.claude/skills/e2e-pass/SKILL.md`: Playwright's bundled Chromium through its `browser.py`. A full pass on the playground hub is `/e2e-pass #N`.
- **Prose that ships.** Run the `unslop` skill over PR bodies, issue bodies, and README and doc prose before publishing them.
- **Architecture decisions.** Record them as ADRs in `docs/adr/`, one decision per file.
- **Secrets.** Local secrets load from `.env`; variable names are in `.env.example`. Ask Jorge to set values.
- **Docker down.** If `docker info` fails, ask Jorge to start Docker Desktop. Don't work around it in WSL.
- **The deployed hub.** Debugging the deployed hub or coder: `docs/agents/playground.md`.

## Agent skills

### Registry skills

Skills in `.claude/skills/` whose `skills-lock.json` source is `jorgesolerrr/skills` are copies of that registry. Change one in the registry, then run `bun run skills:sync` and commit the result. Never edit those copies in place. `bun run check` fails when a copy stops matching its locked hash. `open-pr` and `e2e-pass` belong to this repo and are not in the lock, so edit them here.

The skills kinby ships in its library live in `src/kinby/library/skills`. They are kinby's own copies, with no lock, so edit them there. The software factory suggests them as picks. Its own folder keeps only `implement-ticket` and `repository-survey`, which belong to the factory, so edit them there too.

### Issue tracker

Issues are GitHub Issues on `jorgesolerrr/kinby`, operated via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`, plus `spec`. See `docs/agents/triage-labels.md`.

`ready-for-agent` starts the coder on the box within seconds, so it goes only on tickets cut by the maintainer's `to-tickets` skill. A spec published by the maintainer's `to-spec` skill gets `spec` until it is broken into tickets. These two skills are installed by the maintainer and are not bundled with the repository.

When cutting tickets, a blocked ticket gets `ready-for-agent` too. The factory skips a ticket while it has open blockers.

### Domain docs

Single-context: `CONTEXT.md` at the repo root plus ADRs in `docs/adr/`. See `docs/agents/domain.md`.
