"""Updating a managed instance from an explicitly selected, prepared immutable image."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

from kinby.contracts import (
    INSTANCE_LIST,
    INSTANCE_RECREATE,
    INSTANCE_STATUS,
    INSTANCE_STOP,
    INSTANCE_UPDATE,
    OPERATION_GET,
    ErrorCode,
    ErrorEnvelope,
    InstanceListCommand,
    InstanceListResult,
    InstanceRecreateCommand,
    InstanceStatusCommand,
    InstanceStatusResult,
    InstanceStopCommand,
    InstanceUpdateCommand,
    IntendedState,
    LifecycleOperationResult,
    OperationGetCommand,
    OperationGetResult,
    OperationKind,
    OperationState,
    ProcessState,
    Scope,
)
from kinby.hub import (
    BuiltImage,
    ImageSelection,
    InstanceSpec,
    RecoveredState,
    RuntimeStatus,
)
from tests.test_hub import (
    FakeControl,
    FakeImages,
    FakeRuntime,
    created_instance,
    finished_operation,
    hub_at,
    hub_client,
    started_instance,
)
from tests.test_hub_recreate import CrashOnReplacement


class CandidateImages(FakeImages):
    """One distinct immutable image per selected revision, so a replacement is visible."""

    async def build(self, selection: ImageSelection) -> BuiltImage:
        built = await super().build(selection)
        return replace(
            built,
            artifact=replace(
                built.artifact,
                image_id=f"sha256:{selection.revision}-image",
                revision=f"{selection.revision}-resolved",
            ),
        )


def test_an_update_drains_the_instance_and_replaces_it_with_the_prepared_image(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        runtime = FakeRuntime()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=control)
        client = hub_client(hub)
        created = await started_instance(client, hub)
        memory = hub.instances_directory / str(created.instance_id) / ".state" / "graph.sqlite"
        memory.parent.mkdir(parents=True, exist_ok=True)
        memory.write_text("remembered\n", encoding="utf-8")

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.kind is OperationKind.UPDATE
        assert outcome.state is OperationState.SUCCEEDED
        assert outcome.detail == "Instance updated."
        assert [step.name for step in outcome.steps] == [
            "validate",
            "image",
            "replace",
            "probe",
            "drain",
            "result",
            "container",
            "remove",
            "create",
            "start",
            "ready",
        ]
        # The preparation and the creation built HEAD, then the update built its revision.
        assert [selection.revision for selection in images.selections] == [
            "HEAD",
            "HEAD",
            "v0.2.0",
        ]
        assert control.forces == [False]
        assert runtime.removed == [str(created.instance_id)]
        assert len(runtime.created) == 2
        assert runtime.created[1].image == "sha256:v0.2.0-image"
        assert runtime.created[1].storage == runtime.created[0].storage
        assert runtime.started == [str(created.instance_id)] * 2
        assert memory.read_text(encoding="utf-8") == "remembered\n"

        retained = next(step for step in outcome.steps if step.name == "replace")
        assert "sha256:HEAD-image" in retained.detail
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        summary = listed.instances[0]
        assert summary.image_id == "sha256:v0.2.0-image"
        assert summary.source_revision == "v0.2.0-resolved"
        assert summary.intended_state is IntendedState.RUNNING

    asyncio.run(scenario())


def test_a_candidate_that_cannot_be_prepared_leaves_the_instance_running_on_its_image(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        runtime = FakeRuntime()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=control)
        client = hub_client(hub)
        created = await started_instance(client, hub)
        images.failure = "no such revision: v9.9.9"

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v9.9.9"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.state is OperationState.FAILED
        assert outcome.detail == "no such revision: v9.9.9"
        assert [step.name for step in outcome.steps] == ["validate", "image"]
        assert control.forces == []
        assert runtime.removed == []
        assert len(runtime.created) == 1
        status = await client.call(
            INSTANCE_STATUS,
            InstanceStatusCommand(instance_id=created.instance_id),
        )
        assert isinstance(status, InstanceStatusResult)
        assert status.process is ProcessState.RUNNING
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:HEAD-image"

    asyncio.run(scenario())


def test_updating_a_stopped_instance_leaves_it_stopped(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        client = hub_client(hub)
        created = await created_instance(client)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.state is OperationState.SUCCEEDED
        assert outcome.detail == "Instance updated and left stopped."
        assert [step.name for step in outcome.steps] == [
            "validate",
            "image",
            "replace",
            "remove",
            "create",
        ]
        assert runtime.started == []
        assert runtime.created[1].image == "sha256:v0.2.0-image"
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:v0.2.0-image"
        assert listed.instances[0].intended_state is IntendedState.STOPPED

    asyncio.run(scenario())


class FailingBoot(FakeRuntime):
    """Let the replacement container exit the way an image that cannot run does."""

    def __init__(self) -> None:
        super().__init__()
        self.boots = 0

    async def start(self, instance_id: str) -> None:
        self.boots += 1
        if self.boots == 1:
            await super().start(instance_id)
            return
        self.started.append(instance_id)
        self.states[instance_id] = RuntimeStatus("failed", None, "exited (1)")


def test_a_replacement_that_does_not_boot_fails_and_starts_no_older_image(tmp_path):
    async def scenario() -> None:
        runtime = FailingBoot()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=FakeControl())
        client = hub_client(hub)
        created = await started_instance(client, hub)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.state is OperationState.FAILED
        assert "exited (1)" in outcome.detail
        assert [step.name for step in outcome.steps][-1] == "ready"
        assert outcome.steps[-1].state is OperationState.FAILED
        assert len(runtime.created) == 2
        assert runtime.created[1].image == "sha256:v0.2.0-image"
        assert runtime.started == [str(created.instance_id)] * 2
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:v0.2.0-image"

        hub.close()
        reopened = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        recovery = await reopened.recover()

        assert [instance.state for instance in recovery.instances] == [RecoveredState.FAILED]
        assert "update" in recovery.instances[0].detail
        assert runtime.started == [str(created.instance_id)] * 2

    asyncio.run(scenario())


def test_a_replacement_that_refuses_its_database_fails_the_update_with_the_reason(tmp_path):
    async def scenario() -> None:
        runtime = FailingBoot()
        runtime.log_output = (
            b"booted\n"
            b"instance.sqlite was not upgraded: revision 0002 failed: disk I/O error. It keeps "
            b"the schema, rows and revision it had.\n\n"
        )
        hub = hub_at(
            tmp_path / "hub", runtime=runtime, images=CandidateImages(), control=FakeControl()
        )
        client = hub_client(hub)
        created = await started_instance(client, hub)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.state is OperationState.FAILED
        assert outcome.detail.endswith(
            "exited (1). instance.sqlite was not upgraded: revision 0002 failed: disk I/O "
            "error. It keeps the schema, rows and revision it had."
        )

    asyncio.run(scenario())


class UnreadableLogs(FailingBoot):
    def logs(self, instance_id: str, *, tail: int | None = None) -> AsyncIterator[bytes]:
        raise RuntimeError("the log driver is gone")


def test_a_replacement_whose_output_cannot_be_read_still_fails_with_why_it_stopped(tmp_path):
    async def scenario() -> None:
        runtime = UnreadableLogs()
        hub = hub_at(
            tmp_path / "hub", runtime=runtime, images=CandidateImages(), control=FakeControl()
        )
        client = hub_client(hub)
        created = await started_instance(client, hub)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)

        assert outcome.state is OperationState.FAILED
        assert outcome.detail == (
            "The replacement container stopped before the instance answered: exited (1)."
        )

    asyncio.run(scenario())


class CrashOnCandidate(CandidateImages):
    """Die the way a killed hub process does, while the candidate is being prepared."""

    def __init__(self) -> None:
        super().__init__()
        self.crashed = asyncio.Event()

    async def build(self, selection: ImageSelection) -> BuiltImage:
        # The instance was created from HEAD. The update's candidate is the first other revision.
        if selection.revision != "HEAD":
            self.crashed.set()
            raise asyncio.CancelledError
        return await super().build(selection)


def test_an_interruption_while_the_candidate_is_prepared_leaves_the_instance_running(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        images = CrashOnCandidate()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=FakeControl())
        created = await started_instance(hub_client(hub), hub)
        interrupted = await hub_client(hub).call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(interrupted, LifecycleOperationResult)
        await asyncio.wait_for(images.crashed.wait(), timeout=5)
        await asyncio.sleep(0)
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        recovery = await reopened.recover()
        client = hub_client(reopened)
        failed = await client.call(
            OPERATION_GET,
            OperationGetCommand(operation_id=interrupted.operation_id),
        )

        assert [instance.state for instance in recovery.instances] == [RecoveredState.RUNNING]
        assert isinstance(failed, OperationGetResult)
        assert failed.state is OperationState.FAILED
        assert failed.detail == "The hub stopped before this operation finished."
        assert [step.name for step in failed.steps] == ["validate", "image"]
        assert runtime.removed == []
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:HEAD-image"

    asyncio.run(scenario())


def test_an_interruption_around_the_replacement_is_visible_and_the_update_can_be_asked_again(
    tmp_path,
):
    async def scenario() -> None:
        runtime = CrashOnReplacement()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=FakeControl())
        created = await created_instance(hub_client(hub))
        interrupted = await hub_client(hub).call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(interrupted, LifecycleOperationResult)
        await asyncio.wait_for(runtime.crashed.wait(), timeout=5)
        await asyncio.sleep(0)
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        recovery = await reopened.recover()
        client = hub_client(reopened)
        before = await client.call(INSTANCE_LIST, InstanceListCommand())
        again = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(again, LifecycleOperationResult)
        outcome = await finished_operation(client, again)

        assert [instance.state for instance in recovery.instances] == [RecoveredState.MISSING]
        assert "update" in recovery.instances[0].detail
        assert isinstance(before, InstanceListResult)
        assert before.instances[0].image_id == "sha256:HEAD-image"
        assert outcome.state is OperationState.SUCCEEDED
        assert [step.name for step in outcome.steps] == ["validate", "image", "replace", "create"]
        assert [spec.instance_id for spec in runtime.created].count(str(created.instance_id)) == 2
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:v0.2.0-image"

    asyncio.run(scenario())


class CrashAfterReplacement(FakeRuntime):
    """Die once the replacement container exists and before its image is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.crashed = asyncio.Event()

    async def create(self, spec: InstanceSpec) -> None:
        await super().create(spec)
        if len(self.created) > 1 and not self.crashed.is_set():
            self.crashed.set()
            raise asyncio.CancelledError


def test_an_interruption_after_the_replacement_exists_keeps_that_image(tmp_path):
    async def scenario() -> None:
        runtime = CrashAfterReplacement()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=FakeControl())
        created = await started_instance(hub_client(hub), hub)
        interrupted = await hub_client(hub).call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(interrupted, LifecycleOperationResult)
        await asyncio.wait_for(runtime.crashed.wait(), timeout=5)
        await asyncio.sleep(0)
        hub.close()

        reopened = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        recovery = await reopened.recover()
        client = hub_client(reopened)
        listed = await client.call(INSTANCE_LIST, InstanceListCommand())
        again = await client.call(
            INSTANCE_RECREATE,
            InstanceRecreateCommand(instance_id=created.instance_id),
        )
        assert isinstance(again, LifecycleOperationResult)
        outcome = await finished_operation(client, again)

        assert [instance.state for instance in recovery.instances] == [RecoveredState.FAILED]
        assert "update" in recovery.instances[0].detail
        assert isinstance(listed, InstanceListResult)
        assert listed.instances[0].image_id == "sha256:v0.2.0-image"
        assert listed.instances[0].source_revision == "v0.2.0-resolved"
        assert outcome.state is OperationState.SUCCEEDED
        assert runtime.created[-1].image == "sha256:v0.2.0-image"
        assert runtime.created[-1].storage == runtime.created[0].storage

    asyncio.run(scenario())


def test_a_force_stop_escalates_an_update_s_drain_and_the_update_carries_on(tmp_path):
    async def scenario() -> None:
        control = FakeControl(holds=True)
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=CandidateImages(), control=control)
        client = hub_client(hub)
        created = await started_instance(client, hub)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        await asyncio.wait_for(control.asked.wait(), timeout=5)
        escalated = await client.call(
            INSTANCE_STOP,
            InstanceStopCommand(instance_id=created.instance_id, force=True),
        )
        assert isinstance(escalated, LifecycleOperationResult)
        outcome = await finished_operation(client, accepted)
        later = await client.call(
            INSTANCE_STOP,
            InstanceStopCommand(instance_id=created.instance_id),
        )
        assert isinstance(later, LifecycleOperationResult)
        stopped = await finished_operation(client, later)

        assert escalated.operation_id == accepted.operation_id
        assert outcome.state is OperationState.SUCCEEDED
        assert ("force", "Force stop requested. Interrupting active work.") in [
            (step.name, step.detail) for step in outcome.steps
        ]
        assert runtime.created[1].image == "sha256:v0.2.0-image"
        assert runtime.started == [str(created.instance_id)] * 2
        assert later.operation_id != accepted.operation_id
        assert stopped.kind is OperationKind.STOP
        assert stopped.state is OperationState.SUCCEEDED
        assert control.forces == [False, True, False]

    asyncio.run(scenario())


def test_a_stop_after_a_failed_update_opens_its_own_operation(tmp_path):
    async def scenario() -> None:
        control = FakeControl(refuses=True)
        runtime = FakeRuntime()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=CandidateImages(), control=control)
        client = hub_client(hub)
        created = await started_instance(client, hub)

        accepted = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        assert isinstance(accepted, LifecycleOperationResult)
        failed = await finished_operation(client, accepted)
        control.refuses = False
        later = await client.call(
            INSTANCE_STOP,
            InstanceStopCommand(instance_id=created.instance_id, force=True),
        )
        assert isinstance(later, LifecycleOperationResult)
        stopped = await finished_operation(client, later)

        assert failed.state is OperationState.FAILED
        assert later.operation_id != accepted.operation_id
        assert stopped.kind is OperationKind.STOP
        assert stopped.state is OperationState.SUCCEEDED

    asyncio.run(scenario())


def test_an_update_is_refused_while_another_operation_owns_the_instance(tmp_path):
    async def scenario() -> None:
        control = FakeControl(holds=True)
        runtime = FakeRuntime()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images, control=control)
        client = hub_client(hub)
        created = await started_instance(client, hub)
        stopping = await client.call(
            INSTANCE_STOP,
            InstanceStopCommand(instance_id=created.instance_id),
        )
        assert isinstance(stopping, LifecycleOperationResult)
        await asyncio.wait_for(control.asked.wait(), timeout=5)

        refused = await client.call(
            INSTANCE_UPDATE,
            InstanceUpdateCommand(instance_id=created.instance_id, revision="v0.2.0"),
        )
        control.release.set()
        assert (await finished_operation(client, stopping)).state is OperationState.SUCCEEDED

        assert isinstance(refused, ErrorEnvelope)
        assert refused.code is ErrorCode.INSTANCE_BUSY
        assert refused.retryable
        assert images.selections == [ImageSelection(revision="HEAD")] * 2
        assert len(runtime.created) == 1

    asyncio.run(scenario())


def test_an_unauthorized_update_has_no_effect(tmp_path):
    async def scenario() -> None:
        runtime = FakeRuntime()
        images = CandidateImages()
        hub = hub_at(tmp_path / "hub", runtime=runtime, images=images)
        created = await started_instance(hub_client(hub), hub)

        refused = await hub.dispatcher.dispatch(
            INSTANCE_UPDATE.name,
            {"instance_id": str(created.instance_id), "revision": "v0.2.0"},
            {Scope.HUB_READ},
        )

        assert isinstance(refused, ErrorEnvelope)
        assert refused.code is ErrorCode.PERMISSION_DENIED
        assert images.selections == [ImageSelection(revision="HEAD")] * 2
        assert len(runtime.created) == 1

    asyncio.run(scenario())
