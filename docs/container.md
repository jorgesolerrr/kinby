# Container contract

The root `Dockerfile` builds one image for every kinby instance. Instance identity, behavior, workspace configuration, and state do not belong in the image.

The instance image is the Dockerfile's first stage and its default target. The hub builds instances from that stage alone. The `hub` target adds the built web app at `/usr/local/share/kinby/web`, from a Bun stage that runs only for that target. The Python wheel does not carry the app, and instances never serve it.

## Runtime contract

- Mount one instance directory at `/instance`. The image declares this path as a volume.
- `KINBY_INSTANCE` is set to `/instance`, so commands use the mounted instance unless an explicit path overrides it.
- `KINBY_CONTROL_TOKEN` is the instance's control token. With it set, `kinby serve` carries the contract over WebSocket at `GET /ws` and `GET /control` on the receiver's port, and a caller presents the token as `Authorization: Bearer <token>`. Without it, serve mode starts the receiver alone.
- `kinby repl --connect <url>` drives that socket from outside the container, reading its bearer token from `KINBY_TOKEN`. `kinby repl <dir>` runs the instance in its own process instead, and refuses to start while another process holds the instance's runtime lock at `.state/runtime.lock`.
- Pass provider credentials and other secrets as environment variables at runtime. Do not add them to the image or `kinby.toml`. The Anthropic SDK can use `ANTHROPIC_API_KEY` or an `ant auth login` profile mounted read-only at `/anthropic-profile`.
- The image entrypoint is `kinby-entrypoint`, a shell script that prepares the mounted instance and then runs `kinby` with the container command. The default command is `repl`.
- Runtime data written under the instance's `.state/` directory persists with the mounted instance, including the shadow repository at `.state/snapshots.git` that holds the workspace snapshots.
- The image ships git and uv only. Workspace snapshots run git as a subprocess. Without git, kinby boots with snapshots off and one warning. uv installs a package on top of the image. A package that needs other programs adds them with its own image recipe, as the software factory does for gh, Claude Code, Codex, and agy.

Build the image and inspect the minimal example:

```sh
docker build -t kinby .
docker run --rm \
  --mount type=bind,src="$PWD/examples/instances/minimal",dst=/instance \
  kinby instance show
```

Pass secrets with individual `--env` flags, `--env-file`, or the equivalent setting in the container platform. An env file used by the platform should live outside the image build context.

## Entrypoint

`docker/entrypoint.sh` runs before kinby on every start:

1. Marks every directory safe for git, since a bind-mounted repository belongs to the host user, and sets the commit identity from `GIT_USER_NAME` and `GIT_USER_EMAIL` when they are set.
2. Copies a profile mounted at `/anthropic-profile` into `$HOME/.config/anthropic` with owner-only permissions, unless a copy already exists.
3. Configures git to authenticate through gh when `GH_TOKEN` is set and the image has gh, so `git push` works with the same token gh uses.
4. Clones `[workspace].source` into the workspace path when that path is absent or empty. A non-empty workspace is left untouched, so a later start never overwrites work in progress.
5. When the image has Codex, writes `$HOME/.codex/config.toml` (or the one in `CODEX_HOME`) if the file is absent. Codex takes one skill folder per `[[skills.config]]` entry, so the entrypoint writes one entry for each folder under the workspace's `.claude/skills` directory. It also links `.agents/skills` to that directory because Codex discovers repository skills at `.agents/skills`. Existing config and links are left untouched.

[ADR 0003](adr/0003-container-entrypoint-owns-workspace-cloning.md) records why this boundary belongs to the container entrypoint.

## Hub mount mapping

The hub needs two explicit paths when it runs in a container: the instances directory as the hub sees it and the same directory on the Docker host. Docker bind sources are always host paths. For example, mount host `/srv/kinby` at `/hub` in the hub container, then configure the hub directory as `/hub` and the Docker-host directory as `/srv/kinby`. The hub rejects instance identities that do not resolve to one direct child of its instances directory. Named workspace and Codex volumes do not need path translation.

## Hub deployment

`compose.hub.yaml` is the reference recipe. Caddy terminates TLS for `KINBY_DOMAIN` and forwards every public request to the hub; `KINBY_HUB_DIR` is the hub directory on the Docker host, used both as the bind source for `/hub` and as `--docker-host-directory`. Instances join `kinby_private`. Caddy stays on `kinby_public`, and instance ports stay unpublished, so a client reaches an instance through the hub's relay. `kinby_private` is a normal bridge, so the instance can reach model providers, git, and GitHub.

Every container the hub creates runs as uid `1000:1000`, the image's `kinby` user with home `/home/kinby`. An image built before the base image ended as `kinby` keeps running as root until its instance is updated, since its entrypoint expects root's home. Before the hub creates one, it checks who owns each writable mount: the instance directory, the workspace volume and each login volume. A root helper container with no network and only the `CHOWN`, `FOWNER` and `DAC_OVERRIDE` capabilities runs `chown -R 1000:1000` over any mount uid 1000 does not own, then goes. Storage from when containers ran as root is handed over this way once, on the next recreation or update. A login volume declared under `/root`, such as `/root/.codex`, mounts at the same path under `/home/kinby`, so the volume and its credentials stay as they are.

Every container the hub creates drops all Linux capabilities, sets `no-new-privileges`, and keeps Docker's default seccomp profile. Memory and process limits depend on the kind of container: instances get `2g` and 256 processes, workbenches `4g` and 512, the browser service `3g` and 512, and setup and inspection containers `1g` and 128. CPU stays uncapped. A host that needs other limits sets them with `--instance-memory`, `--workbench-pids` and the other `kinby hub` flags, or with environment variables such as `KINBY_HUB_WORKBENCH_MEMORY`. A flag wins over its variable. The hub container in `compose.hub.yaml` drops all capabilities and sets `no-new-privileges` too. It keeps `DAC_OVERRIDE` and `FOWNER`, because it runs as root and writes into instance directories that uid 1000 owns. Two trust boundaries stay open on purpose. The hub mounts the Docker socket, which is root on the host. Egress on `kinby_private` is open, so instances and workbenches reach any public address.

If a previous hub created `kinby_private` as an internal network, the next instance create or start attaches every container on it, stopped ones included, to a temporary network first. It then recreates `kinby_private` as a normal bridge and moves those containers onto it. A failed step leaves each container on at least one of those networks.

```sh
printf 'KINBY_DOMAIN=kinby.example.com\nKINBY_HUB_DIR=/srv/kinby\n' > .env
docker compose -f compose.hub.yaml up --build --detach
docker compose -f compose.hub.yaml logs hub   # the access token is printed once
```

The hub serves these routes:

| Route | Purpose |
| --- | --- |
| `POST /auth/login` | Exchange the access token for the session cookie the browser carries. |
| `GET /auth/session` | 204 while the cookie's browser session is open, 401 once it has ended. A browser cannot read why a socket upgrade failed, so the web app asks here. |
| `POST /auth/logout` | End the cookie's browser session and clear the cookie. |
| `GET /ws` | The hub's own contract: instances, lifecycle operations. |
| `GET /instances/{instance_id}/ws` | One instance's contract, relayed frame for frame to its private `/ws`. A stopped instance answers 503, an unknown one 404. |
| `POST /instances/{instance_id}/signals/{routine}` | A webhook, forwarded byte for byte. The instance authenticates it and answers it; the hub queues nothing. |
| `POST /signals/{routine}` | The same, for the instance holding the signal alias. |
| `/instances/{instance_id}/mcp/{server}` | An instance's calls to one of its remote MCP servers, under the route token `mcp.route` gave it. The hub adds the server's sign-in or the secrets its headers name and streams both ways untouched. A missing, forged or expired token answers 401, one for another instance or server 403. |
| `/assets`, `/{tail:.*}` | The built web app, with the `index.html` fallback. The hub serves the app the image carries, or the directory `--web-app` names. With neither, these routes are absent. |

The relay reaches an instance's `/ws` only, never its `/control`, so no client that arrives through the hub holds `instance:lifecycle`. Adoption keeps an established webhook URL by claiming the bare signal path:

```sh
kinby hub /srv/kinby signals <instance-id>
```

## The software factory

kinby ships the `software` factory in `src/kinby/factories/shipped/software`. It runs on a workbench built from the `coder` image recipe, which adds its coding clients. Setting it up as a line on that workbench creates its intake routine in the line's owner, which receives the repository's webhook.
