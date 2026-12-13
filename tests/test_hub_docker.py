from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import pytest
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import Mount

from docker import DockerClient
from kinby.contracts import DeclaredSetup, StorageItem, StorageKind
from kinby.core.redaction import REDACTED, SecretRegistry
from kinby.hub import (
    BuiltImage,
    DockerImageBackend,
    DockerRuntime,
    Hub,
    HubRegistry,
    ImageArtifact,
    ImagePreparer,
    ImageSelection,
    InstanceSpec,
    RecoveredState,
    SetupSpec,
    secrets_digest,
)
from kinby.hub.docker import ContainerLimits, DockerBrowserRuntime, ResourceLimits
from kinby.setup import vanilla_description
from tests.test_hub import hub_client, started_instance


class FakeNetworks:
    def get(self, name: str) -> object:
        if name != "kinby_private":
            raise NotFound(name)
        return object()


class FakeContainer:
    def __init__(self, status: str, labels: dict[str, str], name: str = "") -> None:
        self.name = name
        self.status = status
        self.attrs: dict[str, object] = {"State": {"Status": status}}
        self.labels = labels
        self.stop_timeout: int | None = None
        self.removal: dict[str, bool] | None = None

    def reload(self) -> None:
        return None

    def stop(self, timeout: int | None = None) -> None:
        self.stop_timeout = timeout

    def remove(self, *, force: bool = False, v: bool = False) -> None:
        self.removal = {"force": force, "v": v}


class FakeContainers:
    def __init__(self) -> None:
        self.container: FakeContainer | None = None
        self.named: dict[str, FakeContainer] = {}
        self.arguments: tuple[object, object] | None = None
        self.options: dict[str, object] = {}
        self.thread_id: int | None = None
        #: What the next create returns: a container a test drives, or a bare placeholder.
        self.creates: object | None = None
        #: Containers `list` can see. A test that sets `list_error` makes `list` raise it.
        self.present: list[FakeContainer] = []
        self.list_error: DockerException | None = None
        #: Who owns each mount destination, as `stat` prints it. One not here is uid 1000's.
        self.owners: dict[str, str] = {}
        #: Each ownership probe and chown helper, by its options, in the order they ran.
        self.helpers: list[tuple[dict[str, object], FakeInspectionContainer]] = []

    def list(
        self, *, all: bool = False, filters: dict[str, str | Sequence[str]] | None = None
    ) -> Sequence[FakeContainer]:
        if self.list_error is not None:
            raise self.list_error
        labels: str | Sequence[str] = () if filters is None else filters.get("label", ())
        required = (labels,) if isinstance(labels, str) else tuple(labels)
        found = [container for container in self.present if _has_labels(container.labels, required)]
        if all:
            return found
        return [container for container in found if container.status == "running"]

    def create(self, image: object, command: object = None, **options: object) -> object:
        entrypoint = options.get("entrypoint")
        if isinstance(entrypoint, list) and entrypoint[0] in {"stat", "chown"}:
            helper = self._helper([str(argument) for argument in entrypoint])
            self.helpers.append((options, helper))
            return helper
        self.arguments = (image, command)
        self.options = options
        self.thread_id = threading.get_ident()
        return self.creates or object()

    def run(self, image: object, command: object = None, **options: object) -> object:
        return self.create(image, command, **options)

    def _helper(self, entrypoint: Sequence[str]) -> FakeInspectionContainer:
        """What `stat -c '%u:%g %n'` prints over the mounts, or a `chown -R` handing them over."""
        program, *arguments = entrypoint
        if program == "chown":
            for path in arguments[2:]:
                self.owners[path] = arguments[1]
            return FakeInspectionContainer()
        paths = arguments[2:]
        printed = "".join(f"{self.owners.get(path, '1000:1000')} {path}\n" for path in paths)
        return FakeInspectionContainer(stdout=printed.encode())

    def get(self, name: str) -> FakeContainer:
        found = self.named.get(name, self.container)
        if found is None:
            raise NotFound(name)
        if not found.name:
            found.name = name
        return found


class FakeImage:
    def __init__(self, user: str) -> None:
        self.attrs = {"Config": {"User": user}}


class FakeDockerImages:
    def __init__(self, present: set[str]) -> None:
        self.present = present
        #: Images a container still uses, which Docker refuses to remove.
        self.used: set[str] = set()
        #: Images built before the base image switched to kinby, which run as root.
        self.root: set[str] = set()

    def get(self, name: str) -> FakeImage:
        if name not in self.present:
            raise ImageNotFound(name)
        return FakeImage("" if name in self.root else "kinby")

    def remove(self, image: str) -> None:
        if image in self.used:
            raise APIError(f"conflict: unable to delete {image}: image is being used")
        if image not in self.present:
            raise ImageNotFound(image)
        self.present.discard(image)


class FakeDockerVolume:
    def __init__(self, volumes: FakeDockerVolumes, name: str) -> None:
        self._volumes = volumes
        self._name = name

    def remove(self) -> None:
        self._volumes.present.discard(self._name)
        self._volumes.removed.append(self._name)


class FakeDockerVolumes:
    def __init__(self, present: set[str]) -> None:
        self.present = present
        self.removed: list[str] = []

    def get(self, name: str) -> FakeDockerVolume:
        if name not in self.present:
            raise NotFound(name)
        return FakeDockerVolume(self, name)


class FakeDockerClient:
    def __init__(self) -> None:
        self.containers = FakeContainers()
        self.networks = FakeNetworks()
        self.images = FakeDockerImages({"sha256:selected"})
        self.volumes = FakeDockerVolumes({"kinby-alice-workspace"})


def test_docker_runtime_reports_a_missing_image_or_volume_without_creating_either():
    async def scenario() -> list[bool]:
        runtime = DockerRuntime(
            "hub-id",
            network="kinby_private",
            client=cast(DockerClient, FakeDockerClient()),
        )
        return [
            await runtime.has_image("sha256:selected"),
            await runtime.has_image("sha256:gone"),
            await runtime.has_volume("kinby-alice-workspace"),
            await runtime.has_volume("kinby-alice-codex"),
        ]

    assert asyncio.run(scenario()) == [True, False, True, False]


def test_docker_runtime_deletes_a_named_volume_and_takes_a_missing_one_as_deleted():
    client = FakeDockerClient()
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    async def scenario() -> None:
        await runtime.delete_volume("kinby-alice-workspace")
        await runtime.delete_volume("kinby-alice-codex")

    asyncio.run(scenario())

    assert client.volumes.removed == ["kinby-alice-workspace"]
    assert client.volumes.present == set()


def test_docker_runtime_mounts_the_recorded_storage_and_offloads_creation(tmp_path):
    async def scenario() -> tuple[FakeDockerClient, int]:
        client = FakeDockerClient()
        instance_id = str(uuid.uuid4())
        runtime = DockerRuntime(
            "hub-id",
            network="kinby_private",
            client=cast(DockerClient, client),
        )
        loop_thread = threading.get_ident()
        await runtime.create(
            InstanceSpec(
                instance_id=instance_id,
                image="sha256:selected",
                storage=(
                    StorageItem(
                        kind=StorageKind.BIND,
                        source=f"/srv/kinby/instances/{instance_id}",
                        destination="/instance",
                        writable=True,
                    ),
                    StorageItem(
                        kind=StorageKind.VOLUME,
                        source=f"kinby-{instance_id}-workspace",
                        destination="/instance/workspace",
                        writable=True,
                    ),
                    StorageItem(
                        kind=StorageKind.BIND,
                        source="/home/jorge/.config/Anthropic",
                        destination="/anthropic-profile",
                        writable=False,
                    ),
                ),
                env={"TOKEN": "value"},
            )
        )
        return client, loop_thread

    client, loop_thread = asyncio.run(scenario())

    assert client.containers.arguments == ("sha256:selected", ["serve"])
    assert client.containers.thread_id != loop_thread
    name = client.containers.options["name"]
    assert isinstance(name, str)
    assert client.containers.options["labels"] == {
        "kinby.hub": "hub-id",
        "kinby.instance": name,
        # The hub reads the port back off the container when it routes to the instance.
        "kinby.port": "8787",
        # And whether the secrets changed since, without holding any of them.
        "kinby.secrets": secrets_digest({"TOKEN": "value"}),
    }
    mounts = client.containers.options["mounts"]
    assert isinstance(mounts, list)
    assert mounts[0]["Source"].startswith("/srv/kinby/instances/")
    assert mounts[0]["Target"] == "/instance"
    assert mounts[0]["ReadOnly"] is False
    assert mounts[1]["Type"] == "volume"
    assert mounts[2]["ReadOnly"] is True
    assert client.containers.options["network"] == "kinby_private"
    assert client.containers.options["restart_policy"] == {"Name": "unless-stopped"}


def test_an_instance_container_runs_an_init_that_reaps_orphaned_processes():
    client = FakeDockerClient()
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert client.containers.options["init"] is True


def confinement(options: dict[str, object]) -> dict[str, object]:
    """The capability, privilege, and resource options a container was created with."""
    confining = (
        "user",
        "cap_drop",
        "security_opt",
        "mem_limit",
        "pids_limit",
        "nano_cpus",
        "cpu_quota",
    )
    return {key: options[key] for key in confining if key in options}


def test_instance_and_workbench_containers_drop_every_capability_under_their_own_limits():
    client = FakeDockerClient()
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(runtime.create(InstanceSpec(instance_id="alice", image="sha256:selected")))
    instance = confinement(client.containers.options)
    asyncio.run(
        runtime.create(InstanceSpec(instance_id="bench", image="sha256:selected", workbench=True))
    )
    workbench = confinement(client.containers.options)

    # Docker's default seccomp profile stays on, and CPU stays uncapped.
    assert instance == {
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "2g",
        "pids_limit": 256,
    }
    assert workbench == {
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "4g",
        "pids_limit": 512,
    }


def test_a_hub_given_other_limits_creates_its_containers_under_them():
    client = FakeDockerClient()
    limits = ResourceLimits(
        instance=ContainerLimits(memory="512m", pids=64),
        workbench=ContainerLimits(memory="8g", pids=1024),
    )
    runtime = DockerRuntime(
        "hub-id", network="kinby_private", client=cast(DockerClient, client), limits=limits
    )

    asyncio.run(runtime.create(InstanceSpec(instance_id="alice", image="sha256:selected")))
    instance = confinement(client.containers.options)
    asyncio.run(
        runtime.create(InstanceSpec(instance_id="bench", image="sha256:selected", workbench=True))
    )
    workbench = confinement(client.containers.options)

    assert (instance["mem_limit"], instance["pids_limit"]) == ("512m", 64)
    assert (workbench["mem_limit"], workbench["pids_limit"]) == ("8g", 1024)


def test_the_browser_service_drops_every_capability_under_its_own_limits(monkeypatch):
    class Writer:
        def close(self) -> None:
            return None

    async def listening(host: str, port: int) -> tuple[None, Writer]:
        return None, Writer()

    monkeypatch.setattr(asyncio, "open_connection", listening)
    client = FakeDockerClient()
    browser = DockerBrowserRuntime(
        "hub-id", image="kinby-hub", network="kinby_browser", client=cast(DockerClient, client)
    )
    smaller = DockerBrowserRuntime(
        "hub-id",
        image="kinby-hub",
        network="kinby_browser",
        client=cast(DockerClient, client),
        limits=ResourceLimits(browser=ContainerLimits(memory="1g", pids=128)),
    )

    asyncio.run(browser.start())
    default = confinement(client.containers.options)
    asyncio.run(smaller.start())
    overridden = confinement(client.containers.options)

    assert default == {
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "3g",
        "pids_limit": 512,
    }
    assert (overridden["mem_limit"], overridden["pids_limit"]) == ("1g", 128)


def test_the_browser_service_launches_chromium_without_its_sandbox(monkeypatch):
    class Writer:
        def close(self) -> None:
            return None

    async def listening(host: str, port: int) -> tuple[None, Writer]:
        return None, Writer()

    monkeypatch.setattr(asyncio, "open_connection", listening)
    browser = DockerBrowserRuntime(
        "hub-id",
        image="kinby-hub",
        network="kinby_browser",
        client=cast(DockerClient, FakeDockerClient()),
    )

    address = asyncio.run(browser.start())

    # Chromium's own sandbox needs privileges a uid 1000 container without capabilities lacks.
    [options] = parse_qs(urlsplit(address).query)["launch-options"]
    assert json.loads(options)["args"] == ["--no-sandbox"]


#: An instance's writable storage, its login volume where an earlier release declared it, and a
#: profile it only reads.
STORAGE = (
    StorageItem(
        kind=StorageKind.BIND,
        source="/srv/kinby/instances/alice",
        destination="/instance",
        writable=True,
    ),
    StorageItem(
        kind=StorageKind.VOLUME,
        source="kinby-alice-workspace",
        destination="/instance/workspace",
        writable=True,
    ),
    StorageItem(
        kind=StorageKind.VOLUME,
        source="kinby-alice-codex",
        destination="/root/.codex",
        writable=True,
    ),
    StorageItem(
        kind=StorageKind.BIND,
        source="/home/jorge/.config/Anthropic",
        destination="/anthropic-profile",
        writable=False,
    ),
)
WRITABLE_MOUNTS = [
    Mount(target="/instance", source="/srv/kinby/instances/alice", type="bind"),
    Mount(target="/instance/workspace", source="kinby-alice-workspace", type="volume"),
    Mount(target="/home/kinby/.codex", source="kinby-alice-codex", type="volume"),
]


def test_a_login_volume_declared_under_root_s_home_mounts_under_kinby_s_home():
    client = FakeDockerClient()
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(
        runtime.create(InstanceSpec(instance_id="alice", image="sha256:selected", storage=STORAGE))
    )

    # The same named volume, so a signed-in login stays signed in.
    assert client.containers.options["mounts"] == [
        *WRITABLE_MOUNTS,
        Mount(
            target="/anthropic-profile",
            source="/home/jorge/.config/Anthropic",
            type="bind",
            read_only=True,
        ),
    ]


def test_storage_root_owned_is_handed_to_uid_1000_once_before_its_container_is_created():
    client = FakeDockerClient()
    # An instance from when containers ran as root, with a workspace it already handed over.
    client.containers.owners = {"/instance": "0:0", "/home/kinby/.codex": "0:0"}
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))
    spec = InstanceSpec(instance_id="alice", image="sha256:selected", storage=STORAGE)

    asyncio.run(runtime.create(spec))
    (probe, probed), (chown, chowned) = client.containers.helpers

    assert probe == {
        "entrypoint": [
            "stat",
            "-c",
            "%u:%g %n",
            "/instance",
            "/instance/workspace",
            "/home/kinby/.codex",
        ],
        "labels": {"kinby.hub": "hub-id", "kinby.setup": "alice"},
        "mounts": WRITABLE_MOUNTS,
        "network_mode": "none",
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "1g",
        "pids_limit": 128,
    }
    assert chown == {
        "entrypoint": ["chown", "-R", "1000:1000", "/instance", "/home/kinby/.codex"],
        "labels": {"kinby.hub": "hub-id", "kinby.setup": "alice"},
        "mounts": WRITABLE_MOUNTS,
        "network_mode": "none",
        "user": "0:0",
        "cap_drop": ["ALL"],
        "cap_add": ["CHOWN", "FOWNER", "DAC_OVERRIDE"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "1g",
        "pids_limit": 128,
    }
    for helper in (probed, chowned):
        assert helper.events == ["start", "wait", "remove force=True v=True"]
    # The instance's own container comes after, as uid 1000.
    assert client.containers.options["name"] == "alice"

    client.containers.helpers.clear()
    asyncio.run(runtime.create(spec))

    [(probe_again, _)] = client.containers.helpers
    assert probe_again["entrypoint"] == probe["entrypoint"]


def test_an_image_from_before_kinby_keeps_running_as_root_until_its_instance_is_updated():
    """Its entrypoint and logins expect root's home; root-owned storage stays untouched."""
    client = FakeDockerClient()
    client.images.root.add("sha256:selected")
    client.containers.owners = {
        "/instance": "0:0",
        "/instance/workspace": "0:0",
        "/root/.codex": "0:0",
    }
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(
        runtime.create(InstanceSpec(instance_id="alice", image="sha256:selected", storage=STORAGE))
    )

    [(probe, _)] = client.containers.helpers
    assert probe["entrypoint"] == [
        "stat",
        "-c",
        "%u:%g %n",
        "/instance",
        "/instance/workspace",
        "/root/.codex",
    ]
    assert probe["user"] == "0:0"
    assert client.containers.options["user"] == "0:0"
    mounts = client.containers.options["mounts"]
    assert isinstance(mounts, list)
    assert mounts[2]["Target"] == "/root/.codex"


def test_returning_to_a_legacy_root_image_hands_migrated_storage_back_to_root():
    """A legacy root container drops all capabilities, so uid-1000 storage must be handed back."""
    client = FakeDockerClient()
    client.images.root.add("sha256:selected")
    client.containers.owners = {
        "/instance": "1000:1000",
        "/instance/workspace": "1000:1000",
        "/root/.codex": "1000:1000",
    }
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))
    spec = InstanceSpec(instance_id="alice", image="sha256:selected", storage=STORAGE)

    asyncio.run(runtime.create(spec))
    (probe, _), (chown, _) = client.containers.helpers

    assert probe["user"] == "0:0"
    assert chown["entrypoint"] == [
        "chown",
        "-R",
        "0:0",
        "/instance",
        "/instance/workspace",
        "/root/.codex",
    ]
    assert chown["user"] == "0:0"
    assert chown["cap_add"] == ["CHOWN", "FOWNER", "DAC_OVERRIDE"]

    client.containers.helpers.clear()
    asyncio.run(runtime.create(spec))

    [(probe_again, _)] = client.containers.helpers
    assert probe_again["entrypoint"] == probe["entrypoint"]


def test_a_sign_in_on_an_image_from_before_kinby_keeps_root_s_home():
    client = FakeDockerClient()
    client.images.root.add("sha256:selected")
    client.containers.owners = {"/kinby/login": "0:0"}
    client.containers.creates = FakeSetupContainer([])
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(
        runtime.run_setup(
            SetupSpec(
                instance_id="alice",
                image="sha256:selected",
                command=("codex", "login"),
                volume=LOGIN_VOLUME,
            ),
            lambda line: None,
        )
    )

    [(probe, _)] = client.containers.helpers
    assert probe["entrypoint"] == ["stat", "-c", "%u:%g %n", "/kinby/login"]
    assert probe["user"] == "0:0"
    assert client.containers.options["user"] == "0:0"
    assert client.containers.options["tmpfs"] == {"/root/.codex": "uid=0,gid=0,mode=0700"}


def test_a_sign_in_on_a_legacy_root_image_hands_a_migrated_login_volume_back_to_root():
    client = FakeDockerClient()
    client.images.root.add("sha256:selected")
    client.containers.owners = {"/kinby/login": "1000:1000"}
    client.containers.creates = FakeSetupContainer([])
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(
        runtime.run_setup(
            SetupSpec(
                instance_id="alice",
                image="sha256:selected",
                command=("codex", "login"),
                volume=LOGIN_VOLUME,
            ),
            lambda line: None,
        )
    )

    [(_, _), (chown, _)] = client.containers.helpers
    assert chown["entrypoint"] == ["chown", "-R", "0:0", "/kinby/login"]
    assert chown["user"] == "0:0"
    assert chown["cap_add"] == ["CHOWN", "FOWNER", "DAC_OVERRIDE"]


def test_a_chown_that_fails_creates_no_container():
    class Refusing(FakeContainers):
        def _helper(self, entrypoint: Sequence[str]) -> FakeInspectionContainer:
            if entrypoint[0] == "chown":
                return FakeInspectionContainer(
                    stderr=b"chown: Operation not permitted\n", exit_code=1
                )
            return super()._helper(entrypoint)

    client = FakeDockerClient()
    client.containers = Refusing()
    client.containers.owners = {"/instance": "0:0"}
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    with pytest.raises(RuntimeError) as failure:
        asyncio.run(
            runtime.create(
                InstanceSpec(instance_id="alice", image="sha256:selected", storage=STORAGE)
            )
        )

    assert "chown: Operation not permitted" in str(failure.value)
    assert client.containers.arguments is None


def test_a_root_owned_login_volume_is_handed_to_uid_1000_before_a_sign_in():
    client = FakeDockerClient()
    client.containers.owners = {"/kinby/login": "0:0"}
    client.containers.creates = FakeSetupContainer([])
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(
        runtime.run_setup(
            SetupSpec(
                instance_id="alice",
                image="sha256:selected",
                command=("codex", "login"),
                volume=LOGIN_VOLUME,
            ),
            lambda line: None,
        )
    )

    [(_, _), (chown, _)] = client.containers.helpers
    assert chown["entrypoint"] == ["chown", "-R", "1000:1000", "/kinby/login"]
    assert chown["mounts"] == [
        Mount(target="/kinby/login", source="kinby-alice-codex", type="volume")
    ]


def test_inspection_and_setup_containers_follow_the_setup_limits_a_hub_is_given():
    smaller = ResourceLimits(setup=ContainerLimits(memory="256m", pids=32))
    client = FakeDockerClient()
    client.containers.creates = FakeInspectionContainer(
        stdout=vanilla_description().model_dump_json().encode()
    )
    backend = DockerImageBackend("hub-id", cast(DockerClient, client), limits=smaller)
    asyncio.run(backend.describe("sha256:selected"))
    inspection = confinement(client.containers.options)
    client.containers.creates = FakeSetupContainer([])
    runtime = DockerRuntime(
        "hub-id", network="kinby_private", client=cast(DockerClient, client), limits=smaller
    )
    asyncio.run(
        runtime.run_setup(
            SetupSpec(
                instance_id="alice",
                image="sha256:selected",
                command=("codex", "login"),
                volume=LOGIN_VOLUME,
            ),
            lambda line: None,
        )
    )
    setup = confinement(client.containers.options)

    assert (inspection["mem_limit"], inspection["pids_limit"]) == ("256m", 32)
    assert (setup["mem_limit"], setup["pids_limit"]) == ("256m", 32)


class FakeInspectionContainer:
    """An inspection container that prints its output and exits, or one Docker cannot start."""

    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        exit_code: int = 0,
        start_failure: DockerException | None = None,
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.exit_code = exit_code
        self.start_failure = start_failure
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")
        if self.start_failure is not None:
            raise self.start_failure

    def wait(self) -> dict[str, object]:
        self.events.append("wait")
        return {"StatusCode": self.exit_code, "Error": None}

    def logs(self, *, stdout: bool, stderr: bool) -> bytes:
        return (self.stdout if stdout else b"") + (self.stderr if stderr else b"")

    def remove(self, *, force: bool = False, v: bool = False) -> None:
        self.events.append(f"remove force={force} v={v}")


def inspecting(container: FakeInspectionContainer) -> tuple[FakeDockerClient, DockerImageBackend]:
    client = FakeDockerClient()
    client.containers.creates = container
    return client, DockerImageBackend("hub-id", cast(DockerClient, client))


def test_docker_image_backend_asks_the_kinby_in_the_image_what_it_declares():
    container = FakeInspectionContainer(stdout=vanilla_description().model_dump_json().encode())
    client, backend = inspecting(container)

    described = asyncio.run(backend.describe("sha256:selected"))

    assert described == vanilla_description()
    assert client.containers.arguments == ("sha256:selected", ["-m", "kinby.setup"])
    assert client.containers.options == {
        "entrypoint": "python",
        "labels": {"kinby.hub": "hub-id", "kinby.inspection": "sha256:selected"},
        "network_mode": "none",
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "1g",
        "pids_limit": 128,
    }
    # v=True takes the anonymous /instance volume the image declares.
    assert container.events == ["start", "wait", "remove force=True v=True"]


def test_a_failing_image_description_reports_what_it_printed_and_leaves_no_container():
    container = FakeInspectionContainer(stderr=b"No module named kinby.setup\n", exit_code=1)
    _, backend = inspecting(container)

    with pytest.raises(ValueError) as failure:
        asyncio.run(backend.describe("sha256:selected"))

    assert str(failure.value) == (
        "Describing image sha256:selected failed.\nNo module named kinby.setup"
    )
    assert container.events == ["start", "wait", "remove force=True v=True"]


def test_an_inspection_docker_cannot_start_leaves_no_container():
    container = FakeInspectionContainer(start_failure=APIError("cannot start container"))
    _, backend = inspecting(container)

    with pytest.raises(APIError):
        asyncio.run(backend.describe("sha256:selected"))

    assert container.events == ["start", "remove force=True v=True"]


def test_a_reopened_backend_removes_only_the_inspection_containers_this_hub_left_behind():
    # Every container of an instance image inherits the image's label.
    artifact = {"kinby.image-artifact": "true"}
    ours = FakeContainer("created", {"kinby.hub": "hub-id", "kinby.inspection": "sha256:a"})
    other_hub = FakeContainer("created", {"kinby.hub": "other", "kinby.inspection": "sha256:a"})
    instance = FakeContainer("exited", {"kinby.hub": "hub-id", "kinby.instance": "alice"})
    setup = FakeContainer("exited", {"kinby.hub": "hub-id", "kinby.setup": "alice"})
    for container in (ours, other_hub, instance, setup):
        container.labels |= artifact
    client = FakeDockerClient()
    client.containers.present = [ours, other_hub, instance, setup]
    backend = DockerImageBackend("hub-id", cast(DockerClient, client))

    asyncio.run(backend.remove_inspection_containers())

    assert ours.removal == {"force": True, "v": True}
    assert other_hub.removal is None
    assert instance.removal is None
    assert setup.removal is None


def test_the_image_backend_removes_an_image_and_keeps_one_a_container_still_uses():
    client = FakeDockerClient()
    client.images.present |= {"sha256:used"}
    client.images.used.add("sha256:used")
    backend = DockerImageBackend("hub-id", cast(DockerClient, client))

    async def scenario() -> list[bool]:
        return [
            await backend.remove("sha256:selected"),
            await backend.remove("sha256:used"),
            await backend.remove("sha256:gone"),
        ]

    assert asyncio.run(scenario()) == [True, False, True]
    assert client.images.present == {"sha256:used"}


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def _git(repository: Path, *arguments: str) -> None:
    subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)


@pytest.mark.skipif(not docker_available(), reason="Docker daemon is not available")
def test_real_docker_artifact_has_an_immutable_identity_and_excludes_managed_data(tmp_path):
    async def scenario() -> str:
        source = tmp_path / "source"
        (source / "src").mkdir(parents=True)
        (source / "docker").mkdir()
        (source / "instances" / "private" / "workspace").mkdir(parents=True)
        (source / "Dockerfile").write_text(
            'FROM busybox:1.36\nCOPY src /snapshot/src\nCMD ["find", "/snapshot"]\n',
            encoding="utf-8",
        )
        (source / "pyproject.toml").write_text(
            "[project]\nname='artifact-test'\n", encoding="utf-8"
        )
        (source / "uv.lock").write_text("locked\n", encoding="utf-8")
        (source / "README.md").write_text("test\n", encoding="utf-8")
        (source / "LICENSE").write_text("test\n", encoding="utf-8")
        (source / "docker" / "entrypoint.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        (source / "src" / "public.txt").write_text("public\n", encoding="utf-8")
        (source / "instances" / "private" / ".env").write_text(
            "TOKEN=subscription-secret\n", encoding="utf-8"
        )
        (source / "instances" / "private" / "workspace" / "private.txt").write_text(
            "private\n", encoding="utf-8"
        )
        _git(source, "init")
        _git(source, "config", "user.email", "test@example.com")
        _git(source, "config", "user.name", "Test")
        _git(source, "add", ".")
        _git(source, "commit", "-m", "source")
        built = await ImagePreparer(
            source,
            HubRegistry(tmp_path / "hub"),
            DockerImageBackend(str(uuid.uuid4())),
        ).build(ImageSelection("HEAD"))
        artifact = built.artifact
        assert artifact.image_id.startswith("sha256:")
        return artifact.image_id

    image_id = asyncio.run(scenario())
    try:
        result = subprocess.run(
            ["docker", "run", "--rm", image_id],
            check=True,
            capture_output=True,
            text=True,
        )
        assert "/snapshot/src/public.txt" in result.stdout
        assert "private" not in result.stdout
        assert "subscription-secret" not in result.stdout
    finally:
        subprocess.run(
            ["docker", "image", "rm", "--force", image_id],
            check=False,
            capture_output=True,
        )


@pytest.mark.skipif(not docker_available(), reason="Docker daemon is not available")
def test_real_docker_runtime_labels_stopped_and_independent_instances(tmp_path):
    async def scenario() -> None:
        import docker

        client = docker.from_env()
        image = await asyncio.to_thread(client.images.pull, "busybox:1.36")
        network_name = f"kinby-test-{uuid.uuid4().hex}"
        await asyncio.to_thread(client.networks.create, network_name, internal=False)
        hub_id = str(uuid.uuid4())
        runtime = DockerRuntime(hub_id, network=network_name, client=client)
        first = str(uuid.uuid4())
        second = str(uuid.uuid4())
        try:
            for instance_id in (first, second):
                (tmp_path / "instances" / instance_id).mkdir(parents=True)
                await runtime.create(
                    InstanceSpec(
                        instance_id=instance_id,
                        image=image.id,
                        command=("sh", "-c", "sleep 60"),
                    )
                )
            first_container = await asyncio.to_thread(client.containers.get, first)
            assert first_container.status == "created"
            assert first_container.labels == {
                "kinby.hub": hub_id,
                "kinby.instance": first,
                "kinby.port": "8787",
                "kinby.secrets": secrets_digest({}),
            }
            await asyncio.gather(runtime.start(first), runtime.start(second))
            del runtime
            await asyncio.sleep(0.1)
            for instance_id in (first, second):
                container = await asyncio.to_thread(client.containers.get, instance_id)
                await asyncio.to_thread(container.reload)
                assert container.status == "running"
        finally:
            for instance_id in (first, second):
                try:
                    container = await asyncio.to_thread(client.containers.get, instance_id)
                except Exception:
                    continue
                await asyncio.to_thread(container.remove, force=True, v=True)
                for suffix in ("workspace", "codex"):
                    try:
                        volume = await asyncio.to_thread(
                            client.volumes.get,
                            f"kinby-{instance_id}-{suffix}",
                        )
                    except Exception:
                        continue
                    await asyncio.to_thread(volume.remove, force=True)
            network = await asyncio.to_thread(client.networks.get, network_name)
            await asyncio.to_thread(network.remove)

    asyncio.run(scenario())


class PulledImage:
    """Prepare nothing: this image is already on the daemon."""

    def __init__(self, image_id: str) -> None:
        self._image_id = image_id

    async def build(self, selection: ImageSelection) -> BuiltImage:
        artifact = ImageArtifact(
            image_id=self._image_id,
            revision="a" * 40,
            dependency_id="sha256:dependencies",
            base_images=("busybox:1.36",),
        )
        return BuiltImage(artifact, reused=False)

    async def describe(self, artifact: ImageArtifact) -> DeclaredSetup:
        return vanilla_description()

    async def resolve(self, revision: str) -> str:
        return "a" * 40

    async def collect(self) -> None:
        return None


@pytest.mark.skipif(not docker_available(), reason="Docker daemon is not available")
def test_a_real_docker_hub_restart_keeps_one_instance_up_and_starts_the_other_again(tmp_path):
    async def scenario() -> None:
        import docker

        client = docker.from_env()
        context = tmp_path / "image"
        context.mkdir()
        (context / "Dockerfile").write_text(
            'FROM busybox:1.36\nENTRYPOINT ["sh", "-c", "sleep 300"]\n',
            encoding="utf-8",
        )
        await asyncio.to_thread(client.images.pull, "busybox:1.36")
        image, _ = await asyncio.to_thread(
            client.images.build,
            path=str(context),
            rm=True,
            forcerm=True,
            pull=False,
        )
        network_name = f"kinby-test-{uuid.uuid4().hex}"
        await asyncio.to_thread(client.networks.create, network_name, internal=False)
        directory = tmp_path / "hub"
        images = PulledImage(image.id)
        runtime_ids: list[str] = []
        try:
            hub = _docker_hub(directory, network_name, client, images)
            first = await started_instance(hub_client(hub), hub)
            runtime_ids.append(str(first.instance_id))
            second = await started_instance(hub_client(hub), hub, name="bob")
            runtime_ids.append(str(second.instance_id))
            running = await asyncio.to_thread(client.containers.get, str(first.instance_id))
            stopping = await asyncio.to_thread(client.containers.get, str(second.instance_id))
            await asyncio.to_thread(stopping.stop, timeout=1)
            hub.close()

            reopened = _docker_hub(directory, network_name, client, images)
            recovery = await reopened.recover()
            reopened.close()

            assert recovery.unknown_containers == ()
            assert {instance.instance_id: instance.state for instance in recovery.instances} == {
                first.instance_id: RecoveredState.RUNNING,
                second.instance_id: RecoveredState.STARTED,
            }
            kept = await asyncio.to_thread(client.containers.get, str(first.instance_id))
            assert kept.id == running.id
            await asyncio.to_thread(kept.reload)
            assert kept.status == "running"
            started = await asyncio.to_thread(client.containers.get, str(second.instance_id))
            await asyncio.to_thread(started.reload)
            assert started.status == "running"
        finally:
            for runtime_id in runtime_ids:
                await _discard(client, runtime_id)
            network = await asyncio.to_thread(client.networks.get, network_name)
            await asyncio.to_thread(network.remove)
            await asyncio.to_thread(client.images.remove, image.id, force=True)

    asyncio.run(scenario())


def _docker_hub(
    directory: Path,
    network: str,
    client: DockerClient,
    images: PulledImage,
) -> Hub:
    registry = HubRegistry(directory)
    return Hub(
        directory,
        runtime=DockerRuntime(registry.hub_id(), network=network, client=client),
        images=images,
    )


async def _discard(client: DockerClient, runtime_id: str) -> None:
    container = None
    for name in (runtime_id, f"kinby-{runtime_id}"):
        try:
            container = await asyncio.to_thread(client.containers.get, name)
        except Exception:
            continue
        break
    if container is not None:
        await asyncio.to_thread(container.remove, force=True, v=True)
    for suffix in ("workspace", "codex"):
        try:
            volume = await asyncio.to_thread(client.volumes.get, f"kinby-{runtime_id}-{suffix}")
        except Exception:
            continue
        await asyncio.to_thread(volume.remove, force=True)


@pytest.mark.parametrize(
    ("status", "labels", "expected"),
    [
        ("running", {"kinby.port": "8787"}, "http://abc:8787"),
        ("running", {"kinby.port": "9000"}, "http://abc:9000"),
        ("exited", {"kinby.port": "8787"}, None),
        ("running", {}, "http://abc:8787"),
    ],
)
def test_the_docker_runtime_addresses_only_a_running_instance(tmp_path, status, labels, expected):
    client = FakeDockerClient()
    client.containers.container = FakeContainer(status, labels)
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    assert asyncio.run(runtime.address("abc")) == expected


@pytest.mark.parametrize(
    ("labels", "expected"),
    [({"kinby.secrets": "digest"}, "digest"), ({}, None)],
    ids=["labeled", "created-before-the-label"],
)
def test_the_docker_runtime_reads_the_secrets_a_container_was_created_with(labels, expected):
    client = FakeDockerClient()
    client.containers.container = FakeContainer("exited", {"kinby.hub": "hub-id", **labels})
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    described = asyncio.run(runtime.describe("abc"))

    assert described is not None
    assert described.secrets_digest == expected


def test_the_docker_runtime_has_no_address_for_a_container_that_is_gone(tmp_path):
    runtime = DockerRuntime(
        "hub-id",
        network="kinby_private",
        client=cast(DockerClient, FakeDockerClient()),
    )

    assert asyncio.run(runtime.address("abc")) is None


def test_the_docker_runtime_reaches_a_container_that_still_uses_the_legacy_name():
    """Hub records store the unprefixed id; earlier releases named the container kinby-<id>."""
    client = FakeDockerClient()
    client.containers.named["kinby-abc"] = FakeContainer("running", {"kinby.port": "8787"})
    runtime = DockerRuntime(
        "hub-id",
        network="kinby_private",
        client=cast(DockerClient, client),
    )

    async def scenario() -> tuple[str, str | None]:
        status = await runtime.status("abc")
        return status.state, await runtime.address("abc")

    state, address = asyncio.run(scenario())

    assert state == "running"
    assert address == "http://kinby-abc:8787"


def test_docker_runtime_stops_within_the_grace_period(tmp_path):
    async def scenario() -> FakeDockerClient:
        client = FakeDockerClient()
        client.containers.container = FakeContainer("running", {"kinby.port": "8787"})
        runtime = DockerRuntime(
            "hub-id",
            network="kinby_private",
            client=cast(DockerClient, client),
        )
        await runtime.stop("alice", grace_seconds=45)
        return client

    client = asyncio.run(scenario())

    assert client.containers.container is not None
    assert client.containers.container.stop_timeout == 45


class FakeSetupContainer:
    """A setup container that prints its chunks, then exits, or keeps printing until removed."""

    def __init__(self, chunks: list[bytes], exit_code: int | None = 0) -> None:
        self.chunks = chunks
        self.exit_code = exit_code
        self.events: list[str] = []
        self._gone = threading.Event()

    def start(self) -> None:
        self.events.append("start")

    def logs(self, **options: object) -> Iterator[bytes]:
        assert options == {"stdout": True, "stderr": True, "stream": True, "follow": True}
        yield from self.chunks
        if self.exit_code is None:
            self._gone.wait(timeout=5)

    def wait(self) -> dict[str, object]:
        self.events.append("wait")
        return {"StatusCode": self.exit_code, "Error": None}

    def remove(self, *, force: bool = False, v: bool = False) -> None:
        self.events.append(f"remove force={force} v={v}")
        self._gone.set()


LOGIN_VOLUME = StorageItem(
    kind=StorageKind.VOLUME,
    source="kinby-alice-codex",
    destination="/root/.codex",
    writable=True,
)


def run_setup(
    container: FakeSetupContainer, *, seconds: float = 5
) -> tuple[FakeDockerClient, list[str], int | None]:
    client = FakeDockerClient()
    client.containers.creates = container
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))
    lines: list[str] = []

    async def scenario() -> int | None:
        try:
            async with asyncio.timeout(seconds):
                return await runtime.run_setup(
                    SetupSpec(
                        instance_id="alice",
                        image="sha256:selected",
                        command=("codex", "login", "--device-auth"),
                        volume=LOGIN_VOLUME,
                    ),
                    lines.append,
                )
        except TimeoutError:
            return None

    return client, lines, asyncio.run(scenario())


def _has_labels(labels: dict[str, str], required: tuple[object, ...]) -> bool:
    for item in required:
        text = str(item)
        if "=" in text:
            key, value = text.split("=", 1)
            if labels.get(key) != value:
                return False
        elif text not in labels:
            return False
    return True


def test_a_reopened_runtime_removes_setup_containers_this_hub_left_behind():
    ours = FakeContainer("exited", {"kinby.hub": "hub-id", "kinby.setup": "alice"})
    other_hub = FakeContainer("running", {"kinby.hub": "other", "kinby.setup": "bob"})
    instance = FakeContainer("running", {"kinby.hub": "hub-id", "kinby.instance": "alice"})
    client = FakeDockerClient()
    client.containers.present = [ours, other_hub, instance]
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(runtime.remove_setup_containers())

    # v=True takes the anonymous /instance volume with it; Docker keeps named volumes.
    assert ours.removal == {"force": True, "v": True}
    assert other_hub.removal is None
    assert instance.removal is None
    assert client.volumes.removed == []


def test_a_setup_cleanup_the_runtime_cannot_reach_does_not_raise():
    client = FakeDockerClient()
    client.containers.list_error = DockerException("daemon down")
    runtime = DockerRuntime("hub-id", network="kinby_private", client=cast(DockerClient, client))

    asyncio.run(runtime.remove_setup_containers())


def test_a_setup_container_signs_in_on_a_scratch_home_and_copies_it_to_the_volume_on_success():
    container = FakeSetupContainer(
        [b"Open https://auth.example/device and", b" enter AB12-C3D\r\nWaiting", b"\n"]
    )

    client, lines, exit_code = run_setup(container)

    assert client.containers.arguments == ("sha256:selected", None)
    assert client.containers.options == {
        # The login command replaces the image's entrypoint, so kinby never starts.
        "entrypoint": [
            "sh",
            "-c",
            '"$@" && cp -a /home/kinby/.codex/. /kinby/login/',
            "sh",
            "codex",
            "login",
            "--device-auth",
        ],
        "labels": {"kinby.hub": "hub-id", "kinby.setup": "alice"},
        # The login's volume was declared under root's home; uid 1000 signs in under its own.
        "tmpfs": {"/home/kinby/.codex": "uid=1000,gid=1000,mode=0700"},
        "mounts": [Mount(target="/kinby/login", source="kinby-alice-codex", type="volume")],
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "mem_limit": "1g",
        "pids_limit": 128,
    }
    assert lines == [
        "Open https://auth.example/device and enter AB12-C3D",
        "Waiting",
    ]
    assert exit_code == 0
    # v=True takes the anonymous /instance volume with it; Docker keeps named volumes.
    assert container.events == ["start", "wait", "remove force=True v=True"]
    assert client.volumes.removed == []


@pytest.mark.skipif(not docker_available(), reason="Docker daemon is not available")
def test_a_real_sign_in_changes_the_login_volume_only_when_it_succeeds():
    import docker

    client = docker.from_env()
    image = client.images.pull("busybox", tag="1.36")
    volume = client.volumes.create(f"kinby-test-login-{uuid.uuid4().hex}")
    mount = [Mount(target="/v", source=volume.name, type="volume")]
    runtime = DockerRuntime(str(uuid.uuid4()), network="unused", client=client)

    def sign_in(exit_code: int) -> int:
        spec = SetupSpec(
            instance_id="alice",
            image=str(image.id),
            command=("sh", "-c", f"echo new > /root/.codex/auth.json; exit {exit_code}"),
            volume=StorageItem(
                kind=StorageKind.VOLUME,
                source=str(volume.name),
                destination="/root/.codex",
                writable=True,
            ),
        )
        return asyncio.run(runtime.run_setup(spec, lambda line: None))

    def volume_files() -> str:
        printed = client.containers.run(
            image.id,
            ["sh", "-c", "cat /v/auth.json /v/sessions/one"],
            mounts=mount,
            remove=True,
        )
        return cast(bytes, printed).decode()

    try:
        client.containers.run(
            image.id,
            ["sh", "-c", "echo old > /v/auth.json; mkdir /v/sessions; echo kept > /v/sessions/one"],
            mounts=mount,
            remove=True,
        )

        assert sign_in(1) == 1
        assert volume_files() == "old\nkept\n"
        assert sign_in(0) == 0
        assert volume_files() == "new\nkept\n"
    finally:
        volume.remove(force=True)


def test_a_setup_container_that_fails_reports_its_exit_code_and_goes():
    container = FakeSetupContainer([b"error: no device code"], exit_code=1)

    _, lines, exit_code = run_setup(container)

    assert lines == ["error: no device code"]
    assert exit_code == 1
    assert container.events == ["start", "wait", "remove force=True v=True"]


def test_a_setup_container_that_outlives_its_timeout_goes():
    container = FakeSetupContainer([b"Open https://auth.example/device and enter AB12-C3D\n"], None)

    _, lines, exit_code = run_setup(container, seconds=0.1)

    assert lines == ["Open https://auth.example/device and enter AB12-C3D"]
    assert exit_code is None
    assert container.events == ["start", "remove force=True v=True"]


class _RecordingNetwork:
    def __init__(
        self,
        name: str,
        owner: _RecordingNetworks,
        *,
        internal: bool,
        containers: tuple[str, ...] = (),
        labels: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self._owner = owner
        self.containers: dict[str, object] = {container_id: {} for container_id in containers}
        self.attrs: dict[str, object] = {
            "Internal": internal,
            "Containers": self.containers,
            "Labels": dict(labels or {}),
        }
        self.removed = False
        self.fail_connect: set[str] = set()

    def reload(self) -> None:
        return None

    def disconnect(self, container: str, force: bool = False) -> None:
        self._owner.events.append(("disconnect", self.name, container))
        self.containers.pop(container, None)
        if not self._owner.hosts(container):
            self._owner.stranded.append(container)

    def connect(self, container: str) -> None:
        if container in self.fail_connect:
            raise RuntimeError(f"could not attach {container} to {self.name}")
        self._owner.events.append(("connect", self.name, container))
        self.containers[container] = {}

    def remove(self) -> None:
        if self.containers:
            raise RuntimeError("network still has containers attached")
        self._owner.events.append(("remove", self.name))
        self.removed = True


class _RecordingNetworks:
    def __init__(self) -> None:
        self.networks: dict[str, _RecordingNetwork] = {}
        self.created: list[tuple[str, dict[str, object]]] = []
        self.events: list[tuple[str, ...]] = []
        self.stranded: list[str] = []
        self.fail_once: set[str] = set()
        self.hold_create = False
        self.entered = threading.Event()
        self.release = threading.Event()
        self.max_active_creates = 0
        self._active_creates = 0
        self._create_lock = threading.Lock()

    def add(
        self,
        name: str,
        *,
        internal: bool,
        containers: tuple[str, ...] = (),
        labels: dict[str, str] | None = None,
    ) -> _RecordingNetwork:
        network = _RecordingNetwork(
            name,
            self,
            internal=internal,
            containers=containers,
            labels=labels,
        )
        self.networks[name] = network
        return network

    def hosts(self, container: str) -> bool:
        return any(
            container in network.containers
            for network in self.networks.values()
            if not network.removed
        )

    def get(self, name: str) -> _RecordingNetwork:
        network = self.networks.get(name)
        if network is None or network.removed:
            raise NotFound(name)
        return network

    def create(self, name: str, **options: object) -> _RecordingNetwork:
        if name in self.fail_once:
            self.fail_once.remove(name)
            raise RuntimeError("docker could not create the network")
        with self._create_lock:
            self._active_creates += 1
            self.max_active_creates = max(self.max_active_creates, self._active_creates)
            hold = self.hold_create
            self.hold_create = False
        if hold:
            self.entered.set()
            assert self.release.wait(timeout=2)
        with self._create_lock:
            self._active_creates -= 1
        self.events.append(("create", name))
        self.created.append((name, options))
        raw_labels = options.get("labels")
        labels = (
            {str(key): str(value) for key, value in raw_labels.items()}
            if isinstance(raw_labels, dict)
            else {}
        )
        network = _RecordingNetwork(
            name,
            self,
            internal=bool(options.get("internal")),
            labels=labels,
        )
        self.networks[name] = network
        return network


def _runtime_on(tmp_path: Path, networks: _RecordingNetworks) -> DockerRuntime:
    class _Client:
        def __init__(self) -> None:
            self.containers = FakeContainers()
            self.networks = networks
            self.images = FakeDockerImages({"sha256:selected"})

    (tmp_path / "instances" / "abc").mkdir(parents=True)
    return DockerRuntime(
        "hub-id",
        network="kinby_private",
        client=cast(DockerClient, _Client()),
    )


def test_a_missing_network_is_created_with_a_route_out(tmp_path: Path) -> None:
    networks = _RecordingNetworks()
    runtime = _runtime_on(tmp_path, networks)

    asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert networks.created == [
        ("kinby_private", {"internal": False, "labels": {"kinby.hub": "hub-id"}})
    ]


def test_an_empty_internal_network_is_replaced_by_one_with_a_route_out(tmp_path: Path) -> None:
    networks = _RecordingNetworks()
    internal = networks.add("kinby_private", internal=True)
    runtime = _runtime_on(tmp_path, networks)

    asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert internal.removed
    assert networks.stranded == []
    assert networks.created == [
        ("kinby_private_migrate", {"internal": False, "labels": {"kinby.hub": "hub-id"}}),
        ("kinby_private", {"internal": False, "labels": {"kinby.hub": "hub-id"}}),
    ]
    assert networks.get("kinby_private").attrs["Internal"] is False


def test_stopped_containers_move_onto_the_replacement_before_the_old_network_is_removed(
    tmp_path: Path,
) -> None:
    networks = _RecordingNetworks()
    internal = networks.add("kinby_private", internal=True, containers=("stopped-instance", "hub"))
    runtime = _runtime_on(tmp_path, networks)

    asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    restored = networks.get("kinby_private")
    connected_before_disconnect = networks.events.index(
        ("connect", "kinby_private_migrate", "stopped-instance")
    ) < networks.events.index(("disconnect", "kinby_private", "stopped-instance"))
    assert connected_before_disconnect
    assert internal.removed
    assert networks.stranded == []
    assert set(restored.containers) == {"stopped-instance", "hub"}
    assert restored.attrs["Internal"] is False
    with pytest.raises(NotFound):
        networks.get("kinby_private_migrate")


def test_a_failed_migration_leaves_every_container_attached(tmp_path: Path) -> None:
    networks = _RecordingNetworks()
    networks.add("kinby_private", internal=True, containers=("stopped-instance", "hub"))
    networks.fail_once.add("kinby_private")
    runtime = _runtime_on(tmp_path, networks)

    with pytest.raises(RuntimeError, match="could not create"):
        asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert networks.stranded == []
    assert set(networks.get("kinby_private_migrate").containers) == {"stopped-instance", "hub"}

    asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert networks.stranded == []
    assert set(networks.get("kinby_private").containers) == {"stopped-instance", "hub"}
    assert networks.get("kinby_private").attrs["Internal"] is False
    with pytest.raises(NotFound):
        networks.get("kinby_private_migrate")


def test_a_migration_network_owned_by_someone_else_is_left_alone(tmp_path: Path) -> None:
    networks = _RecordingNetworks()
    networks.add("kinby_private", internal=False)
    foreign = networks.add(
        "kinby_private_migrate",
        internal=False,
        containers=("other-workload",),
        labels={"kinby.hub": "other-hub"},
    )
    runtime = _runtime_on(tmp_path, networks)

    with pytest.raises(RuntimeError, match="not owned"):
        asyncio.run(runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected")))

    assert foreign.removed is False
    assert set(foreign.containers) == {"other-workload"}
    assert networks.stranded == []


def test_two_creates_migrate_one_network_at_a_time(tmp_path: Path) -> None:
    networks = _RecordingNetworks()
    networks.hold_create = True
    networks.add("kinby_private", internal=True, containers=("stopped-instance",))
    runtime = _runtime_on(tmp_path, networks)
    (tmp_path / "instances" / "two").mkdir()

    async def both() -> None:
        first = asyncio.create_task(
            runtime.create(InstanceSpec(instance_id="abc", image="sha256:selected"))
        )
        assert await asyncio.to_thread(networks.entered.wait, 2)
        second = asyncio.create_task(
            runtime.create(InstanceSpec(instance_id="two", image="sha256:selected"))
        )
        await asyncio.sleep(0.05)
        assert networks.max_active_creates == 1
        networks.release.set()
        await first
        await second

    asyncio.run(both())

    assert networks.max_active_creates == 1
    assert networks.stranded == []
    assert set(networks.get("kinby_private").containers) == {"stopped-instance"}


class _LoggingContainer(FakeContainer):
    def __init__(self, output: bytes) -> None:
        super().__init__("running", {})
        self.output = output

    def logs(self, **options: object) -> bytes:
        return self.output


def test_the_docker_runtime_returns_container_logs_redacted():
    secret = "hub-secret-value-1637"
    vendor_token = "ghp_" + "a" * 36
    client = FakeDockerClient()
    client.containers.container = _LoggingContainer(f"ready {secret} {vendor_token}\n".encode())
    redaction = SecretRegistry()
    runtime = DockerRuntime(
        "hub-id", network="kinby_private", client=cast(DockerClient, client), redaction=redaction
    )
    redaction.register(secret)

    async def scenario() -> bytes:
        return b"".join([chunk async for chunk in runtime.logs("abc")])

    assert asyncio.run(scenario()) == f"ready {REDACTED} {REDACTED}\n".encode()
