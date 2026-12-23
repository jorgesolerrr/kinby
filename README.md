# kinby

**An open-source, self-hosted software factory.** Your coding agents run fixed steps on your own machines, and learn from every run.

A factory takes a ticket, has a coding agent implement it, runs your checks, opens a pull request and answers its reviews. Code decides which step comes next and what happens when one fails. The agent only does the work inside a step.

> **kinby is changing direction.** It began as a personal AI teammate, and `main` still holds that code. We are cutting it down to the factory described here. The [roadmap](docs/ROADMAP.md) lists what is left, and [ADR 0142](docs/adr/0142-kinby-is-a-software-factory-and-the-teammate-goes.md) explains why. The tag `teammate-final` keeps the last teammate version.

## What it is

- **Your agents, your sign-in.** A step runs Claude Code, Codex or Antigravity through the vendor's own CLI, on the account you already have.
- **Your machines.** Agents work in Docker containers on hardware you run. Using several machines together is on the roadmap.
- **Memory.** Each run leaves a short record of what it learned, and later runs on the same repository can search it. Memory is markdown files you can read.
- **For one person.** kinby has no teams or shared accounts. Pull requests, reviews and checks work with GitHub only.

The name is an invented word, *kin* + *by*: kin at your side.

## Status

There is no release yet. Clone the repo, run `uv sync`, then `uv run kinby --version`. [`CONTEXT.md`](CONTEXT.md) defines the project's terms.

The rest of this page describes the hub as it is on `main` today, instances included.

The single-user hub can now prepare, start, and inspect instances through the typed contract. Run its Docker-backed process with an explicit state directory and source checkout:

```sh
uv run kinby hub .kinby/hub --source .
```

When the hub itself runs in a container, pass `--docker-host-directory` with the same directory's path on the Docker host.

Every start checks what the hub manages. Containers it still has go back to their intended running or stopped state, and the hub prints one line for everything else it found: a container that is gone, an instance whose last operation failed, a container it does not own. It adopts nothing and creates nothing on its own. `instance.recreate` replaces a container when you ask it to, and it is also how a replaced secret reaches one. `instance.secrets.set` writes the value into the instance's protected environment file and says that applying it needs a recreation.

An image or a workbench can declare subscription logins, like Codex's device sign-in, and each one gets a named volume the instance or the workbench owns. `instance.login.start` runs a login's command in a setup container on the instance's image, with that volume and none of the instance's secrets. While it waits, the operation's `sign-in` step carries the URL and the one-time code the command printed. Open the URL, enter the code, and the operation succeeds when the command exits cleanly. After 15 minutes the hub removes the container and reports the code expired. Starting a login that is running returns it with the same code. A login leaves `instance.start` and `instance.stop` free, and `instance.remove` and `instance.delete` refuse while one runs.

Creation marks each declared login pending. It turns `signed_in` or `failed` when a login operation ends. `instance.status` carries the instance's `setup`: each login with its state, and each secret field with whether it holds a value, never the value. `instance.list` sets `setup_pending` while a login is not signed in or a required secret is not set. The web app badges those instances in the sidebar and opens a stopped one on a setup card with its sign-ins, its secrets, and Start. Starting never waits for setup. Instances created before the hub tracked logins read as complete.

`instance.list` also carries each instance's `process` and its `detail`, read from the runtime the way `instance.status` reads them. A container restarting in a loop lists as `starting` with the detail `restarting`, not as running. An instance whose runtime cannot be read still lists, as `unavailable`. The web app's sidebar shows that observed state, and the instance page says when an instance meant to run is restarting or has failed. The app lists the instances again when its window regains focus, and every 30 seconds while the page is visible.

`instance.remove` drains an instance and removes its container, and nothing else. The directory, named volumes, secrets and selected image stay, and so does the hub's record. `instance.list` stops showing it, while `instance.list` with `removed` set shows the retained records with their storage. That storage stays reserved, so no other instance can claim it. `instance.stop` with `force` escalates a removal's drain the way it escalates a stop's. `instance.restore` checks that the directory, the named volumes and the selected image are all still there, then creates the container again under the same hub instance id and leaves it stopped for `instance.start`. When something is missing, the restoration fails and names it. It never puts an empty volume or another image in its place.

`instance.delete.preview` lists what deleting a removed instance would take: the resolved directories and named volumes its record owns as writable. Read-only mounts and directories the manifest references are not on the list. `instance.delete` takes those same lists back and deletes exactly them. It refuses when a target changed since the preview, when another instance's record shares the storage, or when a container still exists under the instance's name. Each target is a step of the operation. What failed stays in the record, so a new preview shows what is left to retry. Once everything is gone, `instance.list` no longer shows the record, with or without `removed`.

The hub serves its contract at `GET /ws` on the `--listen` address, `0.0.0.0:8080` by default. On its first start it prints an access token and never prints it again, so store it then. A client sends that token as `Authorization: Bearer <token>`. A browser posts it to `POST /auth/login` and gets a session cookie back, and `POST /auth/logout` ends that session. `uv run kinby hub .kinby/hub token rotate` replaces the token and ends open sessions. Pass `--web-app <dir>` and the hub serves the built web app from it.

CI gets its own token. `uv run kinby hub .kinby/hub update-token rotate` prints an update token and refuses the one before it. That token can call `instance.update` and `operation.get` and nothing else. `kinby hub update --connect wss://<hub>/ws <hub-instance-id> --revision <sha>` reads it from `KINBY_TOKEN`, starts the update, prints each step as the hub reaches it, and exits non-zero unless the update succeeds. It gives up when the hub does not answer within a minute, or when no poll reaches the hub for ten minutes. A URL that answers without opening a socket, such as one missing `/ws`, fails at once. kinby's own workflow runs the checks on every pull request, and after a green push to `main` it updates the coder to that commit. It needs the repository secrets `KINBY_HUB_URL` (the contract URL), `KINBY_HUB_UPDATE_TOKEN` and `KINBY_CODER_INSTANCE_ID`, and it skips the update with a notice while `KINBY_HUB_URL` is unset. The hub builds from its own source checkout and does not fetch, so the pushed commit has to be there before the update runs.

The hub is also the only public way to an instance. `GET /instances/{instance_id}/ws` relays a client to that instance's private contract, and `POST /instances/{instance_id}/signals/{routine}` forwards a webhook to it unchanged. `compose.hub.yaml` is the reference deployment. Caddy terminates TLS in front of the hub. Instances sit on `kinby_private`, and Caddy stays on `kinby_public`. The instance network has a route out, so an instance can call model providers, git, and GitHub.

An instance that already exists can move under the hub. `instance.adopt.preview` reads the instance directory and the container that runs it, then reports the identity, the storage as the Docker host knows it, the selected image, who manages that container now, what the handoff costs, and every finding that would stop it. The preview changes nothing. `instance.adopt` runs those checks again, drains the previous runtime, writes the hub's control token beside the instance, and recreates the container under hub labels on the private network with the same bind locations and named volumes. A runtime too old to drain is interrupted only when you acknowledge that. The manifest id and persona name stay as they are, and `claim_signals` points the public `/signals/{routine}` path at the adopted instance, so a webhook registered before the hub keeps its URL. Take the instance out of Compose and out of the old update cron first. The preview lists those steps, and the hub rewrites neither.

## Run an instance

The reference deployment is the hub in `compose.hub.yaml`, which runs each instance in its own container. [`docs/container.md`](docs/container.md) has the container contract and the entrypoint. The software factory, the coder that implements kinby's own issues, is the package in [kinby-code-factory](https://github.com/jorgesolerrr/kinby-code-factory).

## Validate `kinby.toml` in an editor

Add this Taplo schema directive as the first line of `kinby.toml`:

```toml
#:schema https://raw.githubusercontent.com/jorgesolerrr/kinby/main/docs/schema/kinby.schema.json
```

The schema comes from the manifest model. After the model changes, regenerate the checked-in
schema with `uv run python -m kinby.instance.schema`.

## License

[Apache-2.0](LICENSE)
