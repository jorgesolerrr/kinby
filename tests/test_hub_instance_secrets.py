"""Instance secrets live beside the instance registry, never in the directory a container mounts at
/instance (ADR 0139)."""

import asyncio
import os
from pathlib import Path
from uuid import UUID

import pytest

from kinby.contracts import (
    INSTANCE_ADOPT,
    INSTANCE_ADOPT_PREVIEW,
    INSTANCE_RECREATE,
    InstanceAdoptCommand,
    InstanceAdoptPreviewCommand,
    InstanceAdoptPreviewResult,
    InstanceRecreateCommand,
    LifecycleOperationResult,
    OperationState,
)
from kinby.hub import Hub
from tests.test_hub import (
    FakeControl,
    FakeImages,
    FakeRuntime,
    created_instance,
    finished_operation,
    hub_at,
    hub_client,
    instance_environment,
)
from tests.test_hub_adoption import CODER_CONTAINER, GITHUB_TOKEN, adopted, existing_coder
from tests.test_hub_deletion import deleted, previewed
from tests.test_hub_removal import removed
from tests.test_hub_workbenches import created as created_workbench


def _directory(hub: Hub, instance_id: UUID) -> Path:
    return hub.instances_directory / str(instance_id)


def _leave_legacy_env(hub: Hub, instance_id: UUID, body: str) -> None:
    """Put the instance as a hub from before ADR 0139 left it: its secrets in its own directory."""
    hub.instance_secrets.path(instance_id).unlink()
    (_directory(hub, instance_id) / ".env").write_text(body, encoding="utf-8")


def test_a_created_instance_holds_its_secrets_in_a_protected_file_outside_its_directory(
    tmp_path,
):
    async def scenario() -> None:
        hub = hub_at(tmp_path / "hub")
        created = await created_instance(hub_client(hub), secrets={"PROVIDER_TOKEN": "private"})

        path = hub.instance_secrets.path(created.instance_id)
        assert path.parent == tmp_path / "hub" / "secrets"
        assert path.stat().st_mode & 0o777 == 0o600
        assert instance_environment(hub, created.instance_id)["PROVIDER_TOKEN"] == "private"
        assert list(_directory(hub, created.instance_id).glob(".env*")) == []

    asyncio.run(scenario())


def test_a_created_workbench_holds_its_secrets_outside_its_directory(tmp_path):
    async def scenario() -> None:
        hub = hub_at(tmp_path / "hub")
        workbench_id = (await created_workbench(hub_client(hub))).workbench_id

        assert instance_environment(hub, workbench_id)["GH_TOKEN"] == "ghp-secret"
        assert list(_directory(hub, workbench_id).glob(".env*")) == []

    asyncio.run(scenario())


def test_recovery_moves_a_legacy_env_out_of_the_instance_directory(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime)
        created = await created_instance(hub_client(hub))
        _leave_legacy_env(hub, created.instance_id, "PROVIDER_TOKEN='legacy'\n")
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime)
        await reopened.recover()

        assert instance_environment(reopened, created.instance_id) == {"PROVIDER_TOKEN": "legacy"}
        assert list(_directory(reopened, created.instance_id).glob(".env*")) == []
        reopened.close()

    asyncio.run(scenario())


def test_a_recreation_moves_a_legacy_env_into_the_new_container(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime)
        client = hub_client(hub)
        created = await created_instance(client)
        _leave_legacy_env(hub, created.instance_id, "PROVIDER_TOKEN='legacy'\n")

        accepted = await client.call(
            INSTANCE_RECREATE, InstanceRecreateCommand(instance_id=created.instance_id)
        )
        assert isinstance(accepted, LifecycleOperationResult)
        assert (await finished_operation(client, accepted)).state is OperationState.SUCCEEDED

        assert runtime.created[-1].env["PROVIDER_TOKEN"] == "legacy"
        assert list(_directory(hub, created.instance_id).glob(".env*")) == []

    asyncio.run(scenario())


def test_an_env_the_container_writes_never_replaces_the_secrets_the_hub_holds(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime)
        client = hub_client(hub)
        created = await created_instance(client, secrets={"PROVIDER_TOKEN": "held"})
        held = instance_environment(hub, created.instance_id)
        (_directory(hub, created.instance_id) / ".env").write_text(
            "PROVIDER_TOKEN='planted'\nKINBY_CONTROL_TOKEN='planted'\nLD_PRELOAD='/x.so'\n",
            encoding="utf-8",
        )

        accepted = await client.call(
            INSTANCE_RECREATE, InstanceRecreateCommand(instance_id=created.instance_id)
        )
        assert isinstance(accepted, LifecycleOperationResult)
        assert (await finished_operation(client, accepted)).state is OperationState.SUCCEEDED

        assert instance_environment(hub, created.instance_id) == held
        assert runtime.created[-1].env == held
        assert list(_directory(hub, created.instance_id).glob(".env*")) == []

    asyncio.run(scenario())


def _plant_link(env: Path, elsewhere: Path) -> None:
    elsewhere.write_text("OTHER_TOKEN='elsewhere'\n", encoding="utf-8")
    env.symlink_to(elsewhere)


def _plant_directories(env: Path, elsewhere: Path) -> None:
    env.mkdir()
    env.with_name(".env.replacing").mkdir()


def _plant_fifo(env: Path, elsewhere: Path) -> None:
    os.mkfifo(env)


@pytest.mark.parametrize("plant", [_plant_link, _plant_directories, _plant_fifo])
def test_recovery_reads_only_a_regular_env_and_survives_anything_else_there(tmp_path, plant):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime)
        created = await created_instance(hub_client(hub))
        hub.instance_secrets.path(created.instance_id).unlink()
        elsewhere = tmp_path / "elsewhere.env"
        plant(_directory(hub, created.instance_id) / ".env", elsewhere)
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime)
        await asyncio.wait_for(reopened.recover(), timeout=10)

        assert instance_environment(reopened, created.instance_id) == {}
        assert not (_directory(reopened, created.instance_id) / ".env").is_symlink()
        if elsewhere.exists():
            assert elsewhere.read_text(encoding="utf-8") == "OTHER_TOKEN='elsewhere'\n"
        reopened.close()

    asyncio.run(scenario())


def test_deleting_a_removed_instance_deletes_its_secrets(tmp_path):
    async def scenario() -> None:
        hub = hub_at(tmp_path / "hub", images=FakeImages())
        client = hub_client(hub)
        created = await created_instance(client)
        await removed(client, created)

        outcome = await deleted(client, await previewed(client, created))

        assert outcome.state is OperationState.SUCCEEDED
        assert not hub.instance_secrets.path(created.instance_id).exists()

    asyncio.run(scenario())


def test_a_handoff_whose_drain_fails_leaves_the_secrets_with_the_previous_runtime(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime, control=FakeControl(refuses=True))
        directory = existing_coder(runtime, tmp_path / "box" / "coder")
        client = hub_client(hub)
        secrets = (directory / ".env").read_text(encoding="utf-8")

        accepted = await client.call(
            INSTANCE_ADOPT,
            InstanceAdoptCommand(path=directory, runtime_id=CODER_CONTAINER, relinquished=True),
        )
        assert isinstance(accepted, LifecycleOperationResult)

        assert (await finished_operation(client, accepted)).state is OperationState.FAILED
        assert (directory / ".env").read_text(encoding="utf-8") == secrets
        assert not hub.instance_secrets.path(accepted.instance_id).exists()

    asyncio.run(scenario())


def test_an_adoption_retried_after_the_env_moved_keeps_the_secrets_it_moved(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime, control=FakeControl())
        directory = existing_coder(runtime, tmp_path / "box" / "coder")
        client = hub_client(hub)
        preview = await client.call(
            INSTANCE_ADOPT_PREVIEW,
            InstanceAdoptPreviewCommand(path=directory, runtime_id=CODER_CONTAINER),
        )
        assert isinstance(preview, InstanceAdoptPreviewResult)
        # An earlier attempt moved the .env in and stopped before the hub took ownership.
        hub.instance_secrets.take(preview.instance_id, directory)

        await adopted(client, directory, CODER_CONTAINER)

        assert runtime.created[-1].env["GITHUB_TOKEN"] == GITHUB_TOKEN

    asyncio.run(scenario())


def test_an_env_recovery_cannot_read_leaves_the_other_instances_recovering(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime)
        client = hub_client(hub)
        unreadable = await created_instance(client, name="alice")
        readable = await created_instance(client, name="bob")
        hub.instance_secrets.path(unreadable.instance_id).unlink()
        (_directory(hub, unreadable.instance_id) / ".env").write_bytes(b"TOKEN='\xff'\n")
        _leave_legacy_env(hub, readable.instance_id, "PROVIDER_TOKEN='legacy'\n")
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime)
        await reopened.recover()

        assert (_directory(reopened, unreadable.instance_id) / ".env").exists()
        assert instance_environment(reopened, readable.instance_id) == {"PROVIDER_TOKEN": "legacy"}
        reopened.close()

    asyncio.run(scenario())
