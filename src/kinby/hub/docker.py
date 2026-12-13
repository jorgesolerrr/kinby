"""Docker implementations of image preparation and the container runtime."""

from __future__ import annotations

import asyncio
import re
import shlex
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import urlencode

from docker.errors import APIError, ContainerError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.models.images import Image
from docker.models.networks import Network
from docker.types import Mount

import docker
from kinby.contracts import ContainerOwner, DeclaredSetup, StorageItem, StorageKind
from kinby.core.redaction import SecretRegistry
from kinby.hub.browser_service import LAUNCH_OPTIONS
from kinby.hub.browser_service import PORT as BROWSER_PORT
from kinby.hub.models import (
    BuildResult,
    ContainerDescription,
    InstanceSpec,
    RuntimeStatus,
    SetupSpec,
    secrets_digest,
)

_FROM = re.compile(r"^(FROM\s+)(\S+)(.*)$", re.MULTILINE | re.IGNORECASE)
_END = object()
#: Where a setup container mounts the login's volume, beside the scratch home it signs in on.
_LOGIN_MOUNT = "/kinby/login"
_BROWSER_START_SECONDS = 60
#: The user every container the hub creates runs as, `kinby` in the base image (ADR 0139).
KINBY_USER = "1000:1000"
_ROOT_USER = "0:0"
_ROOT_HOME = "/root"
_KINBY_HOME = "/home/kinby"
#: All a root helper needs to hand storage to the container's user, whoever owned it.
_CHOWN_CAPABILITIES = ["CHOWN", "FOWNER", "DAC_OVERRIDE"]


@dataclass(frozen=True)
class ContainerLimits:
    """The memory, in Docker's notation such as `2g`, and process count one container gets."""

    memory: str
    pids: int

    def options(self) -> dict[str, object]:
        """Options for a container with no capabilities that cannot gain privileges, under Docker's
        default seccomp profile and these limits. CPU stays uncapped, so builds and test suites can
        burst on a single-user host."""
        return {
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "mem_limit": self.memory,
            "pids_limit": self.pids,
        }


@dataclass(frozen=True)
class ResourceLimits:
    """The limits each kind of container the hub creates runs under (ADR 0139)."""

    instance: ContainerLimits = ContainerLimits(memory="2g", pids=256)
    workbench: ContainerLimits = ContainerLimits(memory="4g", pids=512)
    browser: ContainerLimits = ContainerLimits(memory="3g", pids=512)
    #: Setup and inspection containers.
    setup: ContainerLimits = ContainerLimits(memory="1g", pids=128)


BUILT_IN_LIMITS = ResourceLimits()


class DockerImageBackend:
    """Build immutable images through the blocking Docker SDK off the event loop."""

    def __init__(
        self,
        hub_id: str,
        client: docker.DockerClient | None = None,
        *,
        limits: ResourceLimits = BUILT_IN_LIMITS,
    ) -> None:
        self._hub_id = hub_id
        self._client = client or docker.from_env()
        self._limits = limits.setup

    async def resolve_base_images(self, dockerfile: Path) -> tuple[str, ...]:
        body = dockerfile.read_text(encoding="utf-8")
        sources = [match.group(2) for match in _FROM.finditer(body)]
        images = await asyncio.gather(
            *(asyncio.to_thread(self._client.images.pull, source) for source in sources)
        )
        return tuple(
            self._identity(source, image) for source, image in zip(sources, images, strict=True)
        )

    @staticmethod
    def _identity(source: str, image: Image) -> str:
        attributes = image.attrs or {}
        repo_digests = attributes.get("RepoDigests") or []
        repository = source.split("@", 1)[0].rsplit(":", 1)[0]
        matching = [digest for digest in repo_digests if digest.split("@", 1)[0] == repository]
        return matching[0] if matching else image.id

    async def build(self, context: Path, base_images: tuple[str, ...]) -> BuildResult:
        dockerfile = context / "Dockerfile"
        original = dockerfile.read_text(encoding="utf-8")
        identities = iter(base_images)

        def replace(match: re.Match[str]) -> str:
            return f"{match.group(1)}{next(identities)}{match.group(3)}"

        dockerfile.write_text(_FROM.sub(replace, original), encoding="utf-8")
        image, _ = await asyncio.to_thread(
            self._client.images.build,
            path=str(context),
            rm=True,
            forcerm=True,
            pull=False,
            labels={"kinby.image-artifact": "true"},
        )
        dependencies = await self._dependencies(image)
        return BuildResult(image_id=image.id, dependencies=dependencies)

    async def _dependencies(self, image: Image) -> tuple[str, ...]:
        try:
            output = await self._inspect(str(image.id), ["-m", "pip", "freeze", "--all"])
        except DockerException:
            return ()
        return tuple(sorted(output.decode().splitlines()))

    async def exists(self, image_id: str) -> bool:
        try:
            await asyncio.to_thread(self._client.images.get, image_id)
        except ImageNotFound:
            return False
        return True

    async def remove(self, image_id: str) -> bool:
        try:
            await asyncio.to_thread(self._client.images.remove, image_id)
        except ImageNotFound:
            return True
        except APIError:
            return False
        return True

    async def describe(self, image_id: str) -> DeclaredSetup:
        """Ask the kinby in the image what an instance declares."""
        try:
            output = await self._inspect(image_id, ["-m", "kinby.setup"])
        except ContainerError as exc:
            printed = cast(bytes, exc.stderr or b"").decode(errors="replace").strip()
            raise ValueError(f"Describing image {image_id} failed.\n{printed}") from exc
        return DeclaredSetup.model_validate_json(output)

    async def _inspect(self, image_id: str, command: list[str]) -> bytes:
        """What Python in the image prints running *command*, with no network.

        The container goes however the inspection ends. One a hub that died mid-inspection
        left behind carries this hub's label, for `remove_inspection_containers`.
        The image declares `VOLUME /instance`, and `v=True` takes the anonymous volume too.
        """
        container = await asyncio.to_thread(
            self._client.containers.create,
            image_id,
            command,
            entrypoint="python",
            labels={"kinby.hub": self._hub_id, "kinby.inspection": image_id},
            network_mode="none",
            user=KINBY_USER,
            **self._limits.options(),
        )
        try:
            await asyncio.to_thread(container.start)
            exited = await asyncio.to_thread(container.wait)
            status = int(exited["StatusCode"])
            if status != 0:
                stderr = await asyncio.to_thread(container.logs, stdout=False, stderr=True)
                raise ContainerError(container, status, command, image_id, stderr)
            return cast(bytes, await asyncio.to_thread(container.logs, stdout=True, stderr=False))
        finally:
            await asyncio.to_thread(container.remove, force=True, v=True)

    async def remove_inspection_containers(self) -> None:
        containers = await asyncio.to_thread(
            self._client.containers.list,
            all=True,
            filters={"label": [f"kinby.hub={self._hub_id}", "kinby.inspection"]},
        )
        for container in containers:
            await asyncio.to_thread(container.remove, force=True, v=True)


class DockerRuntime:
    """Manage labeled instance containers without exposing Docker identities upward. Container
    logs come back redacted by *redaction*."""

    def __init__(
        self,
        hub_id: str,
        *,
        network: str,
        client: docker.DockerClient | None = None,
        redaction: SecretRegistry | None = None,
        limits: ResourceLimits = BUILT_IN_LIMITS,
    ) -> None:
        self._hub_id = hub_id
        self._network = network
        self._client = client or docker.from_env()
        self._network_lock = asyncio.Lock()
        self._redaction = redaction if redaction is not None else SecretRegistry()
        self._limits = limits

    async def create(self, spec: InstanceSpec) -> None:
        """Mount exactly the storage inventory the hub recorded, and nothing it did not."""
        runtime_id = spec.instance_id
        await self._ensure_network()
        user = await self._user(spec.image)
        mounts = [
            Mount(
                target=_home(item.destination, user),
                source=item.source,
                type=item.kind.value,
                read_only=not item.writable,
            )
            for item in spec.storage
        ]
        await self._hand_storage(spec.image, runtime_id, mounts, user)
        await asyncio.to_thread(
            self._client.containers.create,
            spec.image,
            list(spec.command),
            name=runtime_id,
            labels={
                "kinby.hub": self._hub_id,
                "kinby.instance": runtime_id,
                "kinby.port": str(spec.port),
                "kinby.secrets": secrets_digest(spec.env),
            },
            environment=dict(spec.env),
            mounts=mounts,
            network=self._network,
            restart_policy={"Name": "unless-stopped"},
            init=True,
            healthcheck={
                "test": ["CMD", "curl", "--fail", f"http://localhost:{spec.port}/health"],
                "interval": 30_000_000_000,
                "timeout": 5_000_000_000,
                "retries": 3,
                "start_period": 10_000_000_000,
            },
            detach=True,
            user=user,
            **(self._limits.workbench if spec.workbench else self._limits.instance).options(),
        )

    async def _user(self, image: str) -> str:
        """Who a container of *image* runs as. An image built before the base image ended as
        kinby has an entrypoint and logins that expect root's home, so it runs as root until
        its instance is updated."""
        found = await asyncio.to_thread(self._client.images.get, image)
        config = (found.attrs or {}).get("Config") or {}
        return KINBY_USER if config.get("User") == "kinby" else _ROOT_USER

    async def _hand_storage(
        self, image: str, owner: str, mounts: Sequence[Mount], user: str
    ) -> None:
        """Make each writable mount *user*'s before a container that runs as it starts.

        Storage from when containers ran as root, a new volume Docker made, or uid 1000 storage
        when returning to a legacy root image (which also runs without capabilities) may belong to
        another user. A probe reads who owns each mount, and only then does a root helper with no
        network and only the capabilities chown needs hand the rest over, once. Both are labeled
        as setup containers, so `remove_setup_containers` takes one a hub that died left behind.
        """
        writable = [mount for mount in mounts if not mount["ReadOnly"]]
        if not writable:
            return
        targets = [str(mount["Target"]) for mount in writable]
        _, printed = await self._run_helper(
            image, owner, writable, ["stat", "-c", "%u:%g %n", *targets], user=user
        )
        owned = {
            path
            for owner_ids, _, path in (line.partition(" ") for line in printed.splitlines())
            if owner_ids == user
        }
        unowned = [target for target in targets if target not in owned]
        if not unowned:
            return
        status, printed = await self._run_helper(
            image,
            owner,
            writable,
            ["chown", "-R", user, *unowned],
            user=_ROOT_USER,
            cap_add=_CHOWN_CAPABILITIES,
        )
        if status != 0:
            raise RuntimeError(f"Handing {', '.join(unowned)} to {user} failed.\n{printed}")

    async def _run_helper(
        self,
        image: str,
        owner: str,
        mounts: Sequence[Mount],
        command: Sequence[str],
        **options: object,
    ) -> tuple[int, str]:
        """Run *command* over *mounts* in a container that goes when it exits, with its output."""
        container = await asyncio.to_thread(
            self._client.containers.create,
            image,
            entrypoint=[*command],
            labels={"kinby.hub": self._hub_id, "kinby.setup": owner},
            mounts=[*mounts],
            network_mode="none",
            **options,
            **self._limits.setup.options(),
        )
        try:
            await asyncio.to_thread(container.start)
            exited = await asyncio.to_thread(container.wait)
            output = await asyncio.to_thread(container.logs, stdout=True, stderr=True)
            return int(exited["StatusCode"]), cast(bytes, output).decode(errors="replace")
        finally:
            await asyncio.to_thread(container.remove, force=True, v=True)

    async def _ensure_network(self) -> None:
        """The instance network exists and has a route out.

        An older hub created this network as internal. Containers move onto a
        temporary network first, including stopped ones, and only then does the
        hub recreate this network and move them back. A failed step leaves every
        container attached to at least one of those networks. One migration
        runs at a time, and a temporary network is used only when this hub
        labeled it.
        """
        async with self._network_lock:
            migrate = await self._owned_migrate_network()
            current = await self._optional_network(self._network)
            if current is not None and _is_internal(current):
                await self._move_off_internal(current)
                current = None
                migrate = await self._owned_migrate_network()
            if current is None:
                await self._create_named(self._network)
                current = await self._required_network(self._network)
            if migrate is not None:
                await self._move_onto(current, migrate)

    @property
    def _migrate_network(self) -> str:
        return f"{self._network}_migrate"

    async def _owned_migrate_network(self) -> Network | None:
        network = await self._optional_network(self._migrate_network)
        if network is None:
            return None
        if _hub_label(network) != self._hub_id:
            raise RuntimeError(
                f"Network {self._migrate_network} already exists and is not owned by this hub."
            )
        return network

    async def _move_off_internal(self, network: Network) -> None:
        migrate = await self._owned_migrate_network()
        if migrate is None:
            await self._create_named(self._migrate_network)
            migrate = await self._required_network(self._migrate_network)
        container_ids = await self._attached(network)
        await self._connect_missing(migrate, container_ids)
        await self._disconnect_present(network, container_ids)
        await asyncio.to_thread(network.remove)

    async def _move_onto(self, target: Network, migrate: Network) -> None:
        container_ids = await self._attached(migrate)
        await self._connect_missing(target, container_ids)
        await self._disconnect_present(migrate, container_ids)
        await asyncio.to_thread(migrate.remove)

    async def _connect_missing(self, network: Network, container_ids: tuple[str, ...]) -> None:
        attached = set(await self._attached(network))
        for container_id in container_ids:
            if container_id in attached:
                continue
            await asyncio.to_thread(network.connect, container_id)
            attached.add(container_id)

    async def _disconnect_present(self, network: Network, container_ids: tuple[str, ...]) -> None:
        attached = set(await self._attached(network))
        for container_id in container_ids:
            if container_id not in attached:
                continue
            await asyncio.to_thread(network.disconnect, container_id, force=True)

    async def _attached(self, network: Network) -> tuple[str, ...]:
        await asyncio.to_thread(network.reload)
        return _attached_containers(_network_attrs(network))

    async def _optional_network(self, name: str) -> Network | None:
        try:
            return await asyncio.to_thread(self._client.networks.get, name)
        except NotFound:
            return None

    async def _required_network(self, name: str) -> Network:
        return await asyncio.to_thread(self._client.networks.get, name)

    async def _create_named(self, name: str) -> None:
        await asyncio.to_thread(
            self._client.networks.create,
            name,
            internal=False,
            labels={"kinby.hub": self._hub_id},
        )

    async def start(self, instance_id: str) -> None:
        container = await self._container(instance_id)
        await asyncio.to_thread(container.start)

    async def stop(self, instance_id: str, *, grace_seconds: int) -> None:
        """Signal the container, then terminate it if the process has not exited by then."""
        container = await self._container(instance_id)
        await asyncio.to_thread(container.stop, timeout=grace_seconds)

    async def remove(self, instance_id: str) -> None:
        container = await self._container(instance_id)
        await asyncio.to_thread(container.remove, v=True)

    async def describe(self, instance_id: str) -> ContainerDescription | None:
        """Read one existing container: its image, the storage it mounts, and who manages it."""
        try:
            container = await self._container(instance_id)
        except NotFound:
            return None
        await asyncio.to_thread(container.reload)
        attributes = container.attrs or {}
        labels = container.labels or {}
        owner, owner_name = self._owner(labels)
        return ContainerDescription(
            runtime_id=instance_id,
            image=str(attributes.get("Image", "")),
            owner=owner,
            owner_name=owner_name,
            storage=_mounted(attributes),
            secrets_digest=labels.get("kinby.secrets"),
        )

    def _owner(self, labels: dict[str, str]) -> tuple[ContainerOwner, str]:
        """Who manages this container, by the label its manager left on it."""
        hub = labels.get("kinby.hub")
        if hub == self._hub_id:
            return ContainerOwner.HUB, hub
        if hub is not None:
            return ContainerOwner.OTHER_HUB, hub
        compose = labels.get("com.docker.compose.project")
        if compose is not None:
            return ContainerOwner.COMPOSE, compose
        return ContainerOwner.UNMANAGED, ""

    async def status(self, instance_id: str) -> RuntimeStatus:
        try:
            container = await self._container(instance_id)
        except NotFound:
            return RuntimeStatus("absent", None)
        await asyncio.to_thread(container.reload)
        attributes = container.attrs or {}
        state = attributes.get("State", {})
        docker_state = state.get("Status", container.status)
        health = state.get("Health", {}).get("Status")
        detail = docker_state
        if docker_state == "running":
            if health == "starting":
                return RuntimeStatus("starting", healthy=False, detail=detail)
            if health == "unhealthy":
                return RuntimeStatus("running", healthy=False, detail=detail)
            return RuntimeStatus(
                "running",
                healthy=True if health == "healthy" else None,
                detail=detail,
            )
        if docker_state == "created":
            return RuntimeStatus("created", None, detail)
        if docker_state in {"restarting", "paused"}:
            return RuntimeStatus("starting", healthy=False, detail=detail)
        if docker_state == "exited" and state.get("ExitCode") == 0:
            return RuntimeStatus("stopped", None, "exited (0)")
        if docker_state == "exited":
            return RuntimeStatus("failed", None, f"exited ({state.get('ExitCode')})")
        return RuntimeStatus("failed", None, detail)

    async def address(self, instance_id: str) -> str | None:
        """The private URL of a running instance, read from the container the hub labeled."""
        try:
            container = await self._container(instance_id)
        except NotFound:
            return None
        await asyncio.to_thread(container.reload)
        attributes = container.attrs or {}
        if attributes.get("State", {}).get("Status") != "running":
            return None
        # Containers created before this label existed listen on the spec default.
        port = container.labels.get("kinby.port", str(InstanceSpec.port))
        name = (container.name or instance_id).lstrip("/")
        return f"http://{name}:{port}"

    async def logs(self, instance_id: str, *, tail: int | None = None) -> AsyncIterator[bytes]:
        container = await self._container(instance_id)
        selected_tail: int | str = tail if tail is not None else "all"
        output = await asyncio.to_thread(
            container.logs, stdout=True, stderr=True, tail=selected_tail
        )
        text = cast(bytes, output).decode(errors="replace")
        yield self._redaction.scrub(text).encode()

    async def list(self) -> Sequence[str]:
        containers = await asyncio.to_thread(
            self._client.containers.list,
            all=True,
            filters={"label": f"kinby.hub={self._hub_id}"},
        )
        return tuple(
            container.labels["kinby.instance"]
            for container in containers
            if "kinby.instance" in container.labels
        )

    async def has_image(self, image: str) -> bool:
        try:
            await asyncio.to_thread(self._client.images.get, image)
        except ImageNotFound:
            return False
        return True

    async def has_volume(self, name: str) -> bool:
        """Whether the named volume exists. Creating a container would make a new, empty one."""
        try:
            await asyncio.to_thread(self._client.volumes.get, name)
        except NotFound:
            return False
        return True

    async def delete_volume(self, name: str) -> None:
        """Delete the named volume. Docker refuses one a container still mounts."""
        try:
            volume = await asyncio.to_thread(self._client.volumes.get, name)
        except NotFound:
            return
        await asyncio.to_thread(volume.remove)

    async def run_setup(self, spec: SetupSpec, output: Callable[[str], None]) -> int:
        """Run the command in a new container with the one volume, and remove it at the end.

        The command replaces the image's entrypoint, so kinby and its scheduler never start.
        It signs in on an empty scratch home where the login keeps its credentials, and what
        it wrote is copied into the volume only when it exits 0, so a sign-in that fails or
        expires leaves the credentials before it working (ADR 0068). The copy replaces files
        of the same name and deletes nothing, because the volume also holds the instance's
        sessions and config.
        The container stays off the instance network, and gets no environment from the hub.
        The image declares `VOLUME /instance`, so Docker gives the container an anonymous
        volume; removing the container with `v=True` takes that volume and keeps the named one.
        """
        volume = spec.volume
        user = await self._user(spec.image)
        home = _home(volume.destination, user)
        login = Mount(
            target=_LOGIN_MOUNT,
            source=volume.source,
            type=volume.kind.value,
            read_only=not volume.writable,
        )
        await self._hand_storage(spec.image, spec.instance_id, [login], user)
        uid, gid = user.split(":")
        container = await asyncio.to_thread(
            self._client.containers.create,
            spec.image,
            entrypoint=[
                "sh",
                "-c",
                f'"$@" && cp -a {shlex.quote(home)}/. {_LOGIN_MOUNT}/',
                "sh",
                *spec.command,
            ],
            labels={"kinby.hub": self._hub_id, "kinby.setup": spec.instance_id},
            tmpfs={home: f"uid={uid},gid={gid},mode=0700"},
            mounts=[login],
            user=user,
            **self._limits.setup.options(),
        )
        try:
            await asyncio.to_thread(container.start)
            stream = await asyncio.to_thread(
                container.logs, stdout=True, stderr=True, stream=True, follow=True
            )
            unfinished = b""
            while (chunk := await asyncio.to_thread(_next_or_end, stream)) is not _END:
                *lines, unfinished = (unfinished + cast(bytes, chunk)).split(b"\n")
                for line in lines:
                    output(_text(line))
            if unfinished:
                output(_text(unfinished))
            exited = await asyncio.to_thread(container.wait)
            return int(exited["StatusCode"])
        finally:
            await asyncio.to_thread(container.remove, force=True, v=True)

    async def remove_setup_containers(self) -> None:
        """Remove setup containers this hub left when it stopped mid-login.

        A login removes its container when the run ends. A hub that dies first does not,
        and the container keeps the login volume mounted, so a later delete fails and a
        new login starts beside the old one.
        """
        try:
            containers = await asyncio.to_thread(
                self._client.containers.list,
                all=True,
                filters={"label": [f"kinby.hub={self._hub_id}", "kinby.setup"]},
            )
        except DockerException:
            return
        for container in containers:
            await asyncio.to_thread(container.remove, force=True, v=True)

    async def _container(self, instance_id: str) -> Container:
        """The recorded runtime id, or the kinby- prefixed name earlier releases used."""
        try:
            return await asyncio.to_thread(self._client.containers.get, instance_id)
        except NotFound:
            if instance_id.startswith("kinby-"):
                raise
            return await asyncio.to_thread(self._client.containers.get, f"kinby-{instance_id}")


class DockerBrowserRuntime:
    """Run the browser service as one container on *network*, which reaches the internet and
    neither the hub's instances nor the user's network (ADR 0113)."""

    def __init__(
        self,
        hub_id: str,
        *,
        image: str,
        network: str,
        client: docker.DockerClient | None = None,
        limits: ResourceLimits = BUILT_IN_LIMITS,
    ) -> None:
        self._name = f"kinby-browser-{hub_id}"
        self._hub_id = hub_id
        self._image = image
        self._network = network
        self._client = client or docker.from_env()
        self._limits = limits.browser

    async def start(self) -> str:
        """Start the service, replacing one a hub that died left running, once it listens."""
        await self.stop()
        await asyncio.to_thread(
            self._client.containers.run,
            self._image,
            ["-m", "kinby.hub.browser_service"],
            entrypoint="python",
            name=self._name,
            labels={"kinby.hub": self._hub_id, "kinby.browser": "true"},
            network=self._network,
            init=True,
            detach=True,
            user=KINBY_USER,
            **self._limits.options(),
        )
        async with asyncio.timeout(_BROWSER_START_SECONDS):
            while True:
                try:
                    _, writer = await asyncio.open_connection(self._name, BROWSER_PORT)
                except OSError:
                    await asyncio.sleep(0.5)
                    continue
                writer.close()
                options = urlencode({"launch-options": LAUNCH_OPTIONS})
                return f"ws://{self._name}:{BROWSER_PORT}/?{options}"

    async def running(self) -> bool:
        try:
            container = await asyncio.to_thread(self._client.containers.get, self._name)
        except NotFound:
            return False
        return container.status == "running"

    async def stop(self) -> None:
        try:
            container = await asyncio.to_thread(self._client.containers.get, self._name)
        except NotFound:
            return
        await asyncio.to_thread(container.remove, force=True)


def _home(destination: str, user: str) -> str:
    """Where a destination under root's home, as logins declared before containers ran as uid
    1000, is for *user*."""
    under_root = destination == _ROOT_HOME or destination.startswith(f"{_ROOT_HOME}/")
    if user == KINBY_USER and under_root:
        return _KINBY_HOME + destination.removeprefix(_ROOT_HOME)
    return destination


def _mounted(attributes: dict[str, object]) -> tuple[StorageItem, ...]:
    """What the container actually mounts: bind sources are the Docker host's own paths."""
    mounts = attributes.get("Mounts")
    if not isinstance(mounts, list):
        return ()
    return tuple(
        StorageItem(
            kind=StorageKind.VOLUME if mount.get("Type") == "volume" else StorageKind.BIND,
            source=str(mount.get("Name") or mount.get("Source", "")),
            destination=str(mount.get("Destination", "")),
            writable=bool(mount.get("RW", False)),
        )
        for mount in mounts
        if isinstance(mount, dict) and mount.get("Type") in {"volume", "bind"}
    )


def _is_internal(network: Network | None) -> bool:
    return bool(_network_attrs(network).get("Internal"))


def _hub_label(network: Network) -> str | None:
    labels = _network_attrs(network).get("Labels")
    if not isinstance(labels, dict):
        return None
    label = labels.get("kinby.hub")
    return label if isinstance(label, str) else None


def _network_attrs(network: Network | None) -> dict[str, object]:
    if network is None:
        return {}
    raw = getattr(network, "attrs", None)
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items()}


def _attached_containers(attrs: dict[str, object]) -> tuple[str, ...]:
    containers = attrs.get("Containers")
    if not isinstance(containers, dict):
        return ()
    return tuple(str(container_id) for container_id in containers)


def _next_or_end(iterator: Iterator[bytes]) -> bytes | object:
    return next(iterator, _END)


def _text(line: bytes) -> str:
    return line.decode(errors="replace").removesuffix("\r")
