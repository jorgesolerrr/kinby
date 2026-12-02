# An agent step falls back to a second coding client when its plan limit stops it

Ticket [#1598](https://github.com/jorgesolerrr/kinby/issues/1598). Until now, a coding client that hit its subscription limit parked the run until its plan window reset, and the run woke on the same engine and model. A workbench with Claude and Codex both signed in could wait days for one of them while the other sat idle.

## Decision

- **An agent step can name a fallback.** `fallback: { engine, model, effort }` in `factory.yaml`, on the step. The engine is a coding client, `claude` or `codex`, so the schema refuses `kinby`. A fallback on the step's own engine needs both the step and the fallback to name a model, and different ones, since a model left out may resolve to the line's for both. The factory check refuses any other, and Codex at effort `max`, on a step or a fallback. The fallback runs on the step's workbench.
- **A limited attempt runs again at once on the fallback.** The hub queues the step again as a new attempt instead of parking the run. It spends no retry.
- **A fallback limited too parks the run until the earlier reset**, its own engine's or the fallback's, and the woken step tries its own engine first. The limited attempts in a row at a step take turns, its own engine first. The hub reads which engine is next from that count, so it needs no extra state, and a hub restart keeps the turn.
- **Each attempt records the engine and model it ran on, and when a limited attempt's plan window resets.** The run's page names the engine and model. Usage already splits by usage source, so a fallback's spend shows under its own source.
- **A fallback attempt starts a new session.** A later step that resumes the step continues the newest session only when that session ran on the later step's engine, and starts a new one when it did not. An attempt recorded before attempts named their engine counts as the step's own.
- **Only a limit triggers the fallback.** A failed, timed-out or asked attempt is handled as before.

## Considered options

- **A list of fallbacks.** Rejected. Kinby ships two coding clients, so a second engine is all a step can have today.
- **A flag on the attempt saying it ran on the fallback.** Rejected. The run of limited attempts already says it, and a same-engine fallback with another model makes a comparison of the recorded engine and model ambiguous.
- **Resume the fallback's session on the step's own engine.** Not possible. Claude and Codex cannot read each other's sessions.
