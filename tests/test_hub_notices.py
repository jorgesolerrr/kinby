"""What an instance's summary tells the user to look at: a kinby revision behind the hub's, an
environment without the hub route it holds, or own turns or a line's factory runs that recalled no
fact all day."""

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

import kinby.hub.service as hub_service
from kinby.cli.client import ContractClient
from kinby.contracts import (
    INSTANCE_LIST,
    INSTANCE_REMOVE,
    INSTANCE_STOP,
    INSTANCE_UPDATE,
    NOTIFICATION_LIST,
    ApiUse,
    FactoryRun,
    HubRouteMissing,
    InstanceListCommand,
    InstanceListResult,
    InstanceNotice,
    InstanceRemoveCommand,
    InstanceStopCommand,
    InstanceUpdateCommand,
    LifecycleOperationResult,
    Line,
    NotificationListCommand,
    NotificationListResult,
    OperationState,
    RevisionBehind,
    RunTokens,
    StatsGetCommand,
    StatsGetResult,
    WorkRecall,
    ZeroRecall,
)
from kinby.core.stats import stats_summary
from kinby.hub import ControlEndpoint, ControlUnreachable, Hub, RuntimeStatus
from kinby.hub.channels import ChannelNotification
from tests.test_hub import (
    FakeControl,
    FakeImages,
    FakeRuntime,
    created_instance,
    finished_operation,
    hub_at,
    hub_client,
    instance_environment,
    started_instance,
)
from tests.test_hub_channels import (
    FakeService,
    FakeTime,
    next_sent,
    paired_channel,
    raised,
    raising,
    until,
)
from tests.test_hub_server import served

#: The revision FakeImages builds, which is the hub's own until a test moves the hub on.
BUILT = "a" * 40
PUBLIC_URL = "https://kinby.example"


async def _notices(client: ContractClient) -> list[InstanceNotice]:
    listed = await client.call(INSTANCE_LIST, InstanceListCommand())
    assert isinstance(listed, InstanceListResult)
    [instance] = listed.instances
    return instance.notices


def test_an_instance_on_the_hubs_revision_has_no_notice(tmp_path):
    async def scenario() -> None:
        hub = hub_at(tmp_path / "hub")
        client = hub_client(hub)
        await started_instance(client, hub)

        assert await _notices(client) == []

    asyncio.run(scenario())


def test_an_instance_behind_the_hubs_revision_says_so(tmp_path):
    async def scenario() -> None:
        images = FakeImages()
        hub = hub_at(tmp_path / "hub", images=images)
        client = hub_client(hub)
        await started_instance(client, hub)

        images.hub_revision = "b" * 40

        assert await _notices(client) == [
            RevisionBehind(
                message="The instance runs kinby aaaaaaa, and the hub is at bbbbbbb.",
                instance_revision=BUILT,
                hub_revision="b" * 40,
            )
        ]

    asyncio.run(scenario())


ROUTE_MISSING = HubRouteMissing(
    message=(
        "The instance cannot reach the hub with the scopes it holds, "
        "line:intake,line:owner,mcp:token,notification:raise. An instance update gives it the "
        "route."
    )
)


def _rewrite_environment(hub: Hub, instance_id: UUID, environment: dict[str, str]) -> None:
    (hub.instances_directory / str(instance_id) / ".env").write_text(
        "".join(f"{name}='{value}'\n" for name, value in environment.items())
    )


def _routed_hub(tmp_path: Path) -> Hub:
    """A hub that gives each instance its hub route."""
    return hub_at(tmp_path / "hub", control=FakeControl(), private_url="http://hub:8080")


def test_an_instance_without_its_hub_route_says_so_until_an_update(tmp_path):
    hub = _routed_hub(tmp_path)

    async def scenario() -> None:
        client = hub_client(hub)
        alice = (await created_instance(client)).instance_id
        environment = instance_environment(hub, alice)
        del environment["KINBY_HUB_URL"]
        del environment["KINBY_HUB_SCOPES"]
        _rewrite_environment(hub, alice, environment)

        assert await _notices(client) == [ROUTE_MISSING]

        updated = await client.call(
            INSTANCE_UPDATE, InstanceUpdateCommand(instance_id=alice, revision=BUILT)
        )
        assert isinstance(updated, LifecycleOperationResult)
        assert (await finished_operation(client, updated)).state is OperationState.SUCCEEDED

        assert await _notices(client) == []
        hub_url = f"http://hub:8080/instances/{alice}/hub"
        assert instance_environment(hub, alice)["KINBY_HUB_URL"] == hub_url

    asyncio.run(scenario())


def test_an_instance_holding_other_scopes_than_the_registry_grants_says_so(tmp_path):
    hub = _routed_hub(tmp_path)

    async def scenario() -> None:
        client = hub_client(hub)
        alice = (await created_instance(client)).instance_id
        environment = instance_environment(hub, alice)
        _rewrite_environment(hub, alice, environment | {"KINBY_HUB_SCOPES": "hub:read"})

        assert await _notices(client) == [ROUTE_MISSING]

    asyncio.run(scenario())


def _notifying_hub(directory: Path, images: FakeImages, service: FakeService) -> Hub:
    return hub_at(
        directory,
        images=images,
        control=FakeControl(),
        channel_kinds={"fake": service.kind()},
        public_url=PUBLIC_URL,
    )


def test_an_instance_notice_raises_one_notification_across_two_hub_starts(tmp_path):
    directory = tmp_path / "hub"
    images = FakeImages()

    async def set_up() -> UUID:
        hub = _notifying_hub(directory, images, FakeService())
        client = hub_client(hub)
        alice = await created_instance(client)
        async with served(hub) as address:
            await paired_channel(client, address)
        hub.close()
        return alice.instance_id

    async def start(key: str) -> list[ChannelNotification]:
        service = FakeService()
        hub = _notifying_hub(directory, images, service)
        await hub.recover()
        await raised(raising(hub, alice), key)
        await until(lambda: any(sent.title == key for sent in service.attempts))
        hub.close()
        return [sent for sent in service.attempts if sent.header.startswith("alice")]

    alice = asyncio.run(set_up())
    images.hub_revision = "b" * 40
    first = asyncio.run(start("first start"))
    second = asyncio.run(start("second start"))

    assert {sent.title for sent in first} == {"Revision behind", "first start"}
    [notice] = [sent for sent in first if sent.title == "Revision behind"]
    assert notice.header == "alice · Instance notice"
    assert notice.text.startswith("The instance runs kinby aaaaaaa")
    assert notice.link == f"{PUBLIC_URL}/instances/{alice}"
    assert notice.options == ("Mute this instance",)
    assert [sent.title for sent in second] == ["second start"]


def test_a_registry_from_before_instance_notices_keeps_its_notifications_and_raises_one(
    tmp_path,
):
    directory = tmp_path / "hub"
    images = FakeImages()

    async def set_up() -> UUID:
        service = FakeService()
        hub = _notifying_hub(directory, images, service)
        client = hub_client(hub)
        alice = await created_instance(client)
        async with served(hub) as address:
            await paired_channel(client, address)
        await raised(raising(hub, alice.instance_id), "before")
        await next_sent(service)
        hub.close()
        return alice.instance_id

    async def start() -> list[ChannelNotification]:
        service = FakeService()
        hub = _notifying_hub(directory, images, service)
        await hub.recover()
        await until(lambda: any(sent.title == "Revision behind" for sent in service.attempts))
        hub.close()
        return service.attempts

    asyncio.run(set_up())
    with sqlite3.connect(directory / "registry.sqlite") as connection:
        connection.executescript(
            """
            CREATE TABLE notifications_before (
                id TEXT PRIMARY KEY,
                instance_id TEXT NOT NULL,
                source_key TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                header TEXT NOT NULL,
                title TEXT NOT NULL,
                text TEXT NOT NULL,
                link TEXT,
                options TEXT NOT NULL,
                raised_at TEXT NOT NULL,
                UNIQUE (instance_id, source_key)
            );
            INSERT INTO notifications_before
            SELECT id, instance_id, source_key, thread_id, header, title, text, link, options,
                raised_at
            FROM notifications;
            DROP TABLE notifications;
            ALTER TABLE notifications_before RENAME TO notifications;
            """
        )
    images.hub_revision = "b" * 40
    sent = asyncio.run(start())

    assert [notice.header for notice in sent] == ["alice · Instance notice"]
    with sqlite3.connect(directory / "registry.sqlite") as connection:
        rows = connection.execute("SELECT title FROM notifications ORDER BY rowid")
        titles = [row[0] for row in rows]
    assert titles == ["before", "Revision behind"]


def test_an_instance_update_raises_the_notices_that_appeared_since(tmp_path):
    async def scenario() -> None:
        images = FakeImages()
        service = FakeService()
        hub = _notifying_hub(tmp_path / "hub", images, service)
        client = hub_client(hub)
        await created_instance(client)
        bob = await created_instance(client, name="bob")
        async with served(hub) as address:
            await paired_channel(client, address)
        images.hub_revision = "b" * 40

        updated = await client.call(
            INSTANCE_UPDATE, InstanceUpdateCommand(instance_id=bob.instance_id, revision=BUILT)
        )
        assert isinstance(updated, LifecycleOperationResult)
        await finished_operation(client, updated)

        await until(
            lambda: any(sent.header == "alice · Instance notice" for sent in service.attempts)
        )

    asyncio.run(scenario())


def _recall(turns: int, *, recalled: int = 0, facts: int = 2) -> StatsGetResult:
    """What an instance answers for the last 24 hours: its own *turns*, of which *recalled*
    recalled a fact, beside a factory run that recalled one."""
    return StatsGetResult(
        records=[],
        buckets=[],
        total=stats_summary([], []),
        plan_use=[],
        limits=[],
        unpriced_models=[],
        runs=[],
        recall=WorkRecall(
            work=turns + 1,
            recalled=recalled + 1,
            facts=facts,
            never_recalled=[],
            weeks=[],
            turns=turns,
            turns_recalled=recalled,
        ),
    )


ZERO_RECALL = ZeroRecall(
    message=(
        "None of the 5 own turns in the last 24 hours recalled a fact, though memory holds live "
        "facts. Stats shows the recall share."
    ),
    work=5,
)


def _recall_hub(tmp_path: Path, control: FakeControl, time: FakeTime, **options) -> Hub:
    return hub_at(
        tmp_path / "hub", control=control, clock=time.clock, public_url=PUBLIC_URL, **options
    )


async def _notices_of(client: ContractClient, instance_id: UUID) -> list[InstanceNotice]:
    listed = await client.call(INSTANCE_LIST, InstanceListCommand())
    assert isinstance(listed, InstanceListResult)
    [instance] = [found for found in listed.instances if found.instance_id == instance_id]
    return instance.notices


async def _notified(client: ContractClient, instance_id: UUID) -> list[tuple[str, str | None]]:
    listed = await client.call(NOTIFICATION_LIST, NotificationListCommand(instance_id=instance_id))
    assert isinstance(listed, NotificationListResult)
    return [(notification.title, notification.link) for notification in listed.notifications]


def test_the_hub_sweeps_recall_once_it_recovers_and_notifies_through_a_channel(tmp_path):
    async def scenario() -> None:
        control, time, service = FakeControl(), FakeTime(), FakeService()
        hub = _recall_hub(tmp_path, control, time, channel_kinds={"fake": service.kind()})
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        async with served(hub) as address:
            await paired_channel(client, address)
        control.usage[f"http://kinby-{alice}:8787"] = _recall(5)

        await hub.recover()
        sent = (await next_sent(service)).notification

        assert control.stats_asked[0] == StatsGetCommand(
            since=time.now - timedelta(hours=24), until=time.now
        )
        assert await _notices_of(client, alice) == [ZERO_RECALL]
        assert sent.title == "Zero recall"
        assert sent.header == "alice · Instance notice"
        assert sent.text.startswith("None of the 5 own turns in the last 24")
        assert sent.link == f"{PUBLIC_URL}/instances/{alice}/stats"
        hub.close()

    asyncio.run(scenario())


def test_closing_the_hub_cancels_the_hourly_recall_sweep(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(hub_service, "_RECALL_SWEEP_SECONDS", 0)

    class _SignallingControl(FakeControl):
        def __init__(self) -> None:
            super().__init__()
            self.swept = asyncio.Event()

        async def stats(
            self, endpoint: ControlEndpoint, command: StatsGetCommand
        ) -> StatsGetResult:
            self.swept.set()
            return await super().stats(endpoint, command)

    async def scenario() -> None:
        control, time = _SignallingControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        control.usage[f"http://kinby-{alice}:8787"] = _recall(0)

        await hub.recover()
        await asyncio.wait_for(control.swept.wait(), timeout=5)
        hub.close()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert len(control.stats_asked) == 1

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())

    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_a_runtime_error_on_one_instance_does_not_block_other_recall_notices(tmp_path):
    class _FailingRuntime(FakeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.failing: set[str] = set()

        async def status(self, instance_id: str) -> RuntimeStatus:
            if instance_id in self.failing:
                raise RuntimeError("container vanished during reload")
            return await super().status(instance_id)

    async def scenario() -> None:
        runtime, control, time = _FailingRuntime(), FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time, runtime=runtime)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        bob = (await started_instance(client, hub, name="bob")).instance_id
        bob_record = hub.registry.instance(bob)
        assert bob_record is not None
        runtime.failing.add(bob_record.runtime_id)
        control.usage[f"http://kinby-{alice}:8787"] = _recall(5)

        await hub.sweep_recall()

        assert await _notices_of(client, alice) == [ZERO_RECALL]
        assert await _notified(client, alice) == [
            ("Zero recall", f"{PUBLIC_URL}/instances/{alice}/stats")
        ]

    asyncio.run(scenario())


def test_a_transient_unreachable_sweep_keeps_an_active_notice_until_recovery_or_stop(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        address = f"http://kinby-{alice}:8787"
        control.usage[address] = _recall(5)
        notice = ("Zero recall", f"{PUBLIC_URL}/instances/{alice}/stats")

        await hub.sweep_recall()
        assert await _notices_of(client, alice) == [ZERO_RECALL]
        assert await _notified(client, alice) == [notice]

        control.usage[address] = ControlUnreachable("timed out")
        time.now += timedelta(days=1)
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == [ZERO_RECALL]
        assert await _notified(client, alice) == [notice]

        stopped = await client.call(INSTANCE_STOP, InstanceStopCommand(instance_id=alice))
        assert isinstance(stopped, LifecycleOperationResult)
        assert (await finished_operation(client, stopped)).state is OperationState.SUCCEEDED
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []

    asyncio.run(scenario())


def test_a_zero_recall_notifies_once_a_utc_day_and_clears_once_recall_resumes(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        address = f"http://kinby-{alice}:8787"
        control.usage[address] = _recall(5)
        notice = ("Zero recall", f"{PUBLIC_URL}/instances/{alice}/stats")

        await hub.sweep_recall()
        time.now += timedelta(hours=1)
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == [ZERO_RECALL]
        assert await _notified(client, alice) == [notice]

        time.now += timedelta(days=1)
        await hub.sweep_recall()

        assert await _notified(client, alice) == [notice, notice]

        control.usage[address] = _recall(5, recalled=1)
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "answer",
    [_recall(4), _recall(5, recalled=1), _recall(5, facts=0)],
    ids=["fewer than 5 turns", "a turn recalled a fact", "no live fact"],
)
def test_a_sweep_stays_silent_on_an_instance_whose_recall_is_not_zero(tmp_path, answer):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        control.usage[f"http://kinby-{alice}:8787"] = answer

        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []
        assert await _notified(client, alice) == []

    asyncio.run(scenario())


async def _line(
    hub: Hub, owner: UUID, runs: int, workbench: UUID | None = None
) -> tuple[Line, list[FactoryRun]]:
    """The checks factory set up under *owner* on *workbench*, or on a new one, neither running,
    and *runs* of its factory runs, created now, oldest first."""
    if workbench is None:
        workbench = (
            await created_instance(hub_client(hub), name=f"bench-{uuid4().hex[:6]}")
        ).instance_id
    line = Line(
        line_id=uuid4(),
        factory="checks",
        workbench_id=workbench,
        owner_id=owner,
        model=None,
        usd_per_day=None,
        intake=None,
    )
    hub.registry.add_line(line)
    made = [
        hub.registry.open_run(owner, "checks", {"issue": issue}, "test", line.line_id)[0]
        for issue in range(runs)
    ]
    return line, made


def _ran(answer: StatsGetResult, runs: list[FactoryRun], *, recalled: int = 0) -> StatsGetResult:
    """*answer*, holding the tokens of *runs*, the first *recalled* of which recalled a fact."""
    return answer.model_copy(
        update={
            "runs": [
                RunTokens(
                    run_id=run.run_id,
                    api=ApiUse(input_tokens=0, output_tokens=0),
                    subscriptions=[],
                    recalled_fact=i < recalled,
                )
                for i, run in enumerate(runs)
            ]
        }
    )


def _workbench(hub: Hub, line: Line) -> str:
    record = hub.registry.instance(line.workbench_id)
    assert record is not None
    return record.manifest_id


def _line_zero_recall(hub: Hub, line: Line, runs: int = 5) -> ZeroRecall:
    workbench = _workbench(hub, line)
    return ZeroRecall(
        message=(
            f'None of the {runs} factory runs of line "checks" on workbench "{workbench}" in the '
            "last 24 hours recalled a fact, though memory holds live facts. Stats shows the recall "
            "share."
        ),
        line_id=line.line_id,
        factory="checks",
        workbench=workbench,
        work=runs,
    )


def _line_notified(hub: Hub, line: Line) -> tuple[str, str]:
    """The title and link of the notification a line's zero recall raises."""
    title = f'Zero recall in line "checks" on "{_workbench(hub, line)}"'
    return title, f"{PUBLIC_URL}/instances/{line.owner_id}/stats"


def _next_midnight(moment: datetime) -> datetime:
    return datetime.combine(
        moment.astimezone(UTC).date() + timedelta(days=1), datetime.min.time(), UTC
    )


def test_a_line_whose_runs_recalled_no_fact_raises_a_notice_though_its_owners_turns_did(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        line, runs = await _line(hub, alice, 5)
        time.now = runs[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(5, recalled=1), runs)

        await hub.sweep_recall()

        assert control.stats_asked == [
            StatsGetCommand(since=time.now - timedelta(hours=24), until=time.now)
        ]
        assert await _notices_of(client, alice) == [_line_zero_recall(hub, line)]
        assert await _notified(client, alice) == [_line_notified(hub, line)]

    asyncio.run(scenario())


def test_each_line_and_the_owners_turns_notify_apart_once_a_utc_day_until_recall_resumes(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        checks, checked = await _line(hub, alice, 5)
        other, others = await _line(hub, alice, 6)
        time.now = others[-1].created_at
        address = f"http://kinby-{alice}:8787"
        control.usage[address] = _ran(_recall(5), [*checked, *others])
        turns = ("Zero recall", f"{PUBLIC_URL}/instances/{alice}/stats")
        day = sorted([turns, _line_notified(hub, checks), _line_notified(hub, other)])

        await hub.sweep_recall()
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == [
            ZERO_RECALL,
            _line_zero_recall(hub, checks),
            _line_zero_recall(hub, other, 6),
        ]
        assert sorted(await _notified(client, alice)) == day

        time.now = _next_midnight(time.now)
        await hub.sweep_recall()

        assert sorted(await _notified(client, alice)) == sorted(day * 2)

        control.usage[address] = _ran(_recall(5), [*others, *checked], recalled=1)
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == [ZERO_RECALL, _line_zero_recall(hub, checks)]

    asyncio.run(scenario())


class _SteppingTime(FakeTime):
    """A clock that, once it steps, moves a day on every read."""

    stepping = False

    def clock(self) -> datetime:
        now = self.now
        if self.stepping:
            self.now += timedelta(days=1)
        return now


def test_each_zero_recall_is_keyed_by_the_utc_day_it_was_raised_on(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), _SteppingTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        checks, checked = await _line(hub, alice, 5)
        other, others = await _line(hub, alice, 5)
        time.now = others[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(5), [*checked, *others])
        time.stepping = True

        await hub.sweep_recall()

        listed = await client.call(NOTIFICATION_LIST, NotificationListCommand(instance_id=alice))
        assert isinstance(listed, NotificationListResult)
        raised = {each.notification_id: each.raised_at for each in listed.notifications}
        scopes = ["turns", f"line:{checks.line_id}", f"line:{other.line_id}"]
        keyed = {
            hub.registry.notification_id(alice, f"zero_recall:{scope}:{at.date()}")
            for scope in scopes
            for at in raised.values()
        }
        assert len(raised) == 3
        assert keyed - {None} == set(raised)

    asyncio.run(scenario())


def test_lines_on_workbenches_of_one_name_name_each_workbench_by_its_id_as_well(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        removed = (await created_instance(client, name="bench")).instance_id
        removal = await client.call(INSTANCE_REMOVE, InstanceRemoveCommand(instance_id=removed))
        assert isinstance(removal, LifecycleOperationResult)
        assert (await finished_operation(client, removal)).state is OperationState.SUCCEEDED
        current = (await created_instance(client, name="bench")).instance_id
        _, olds = await _line(hub, alice, 5, removed)
        _, news = await _line(hub, alice, 5, current)
        time.now = news[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(0), [*olds, *news])

        await hub.sweep_recall()

        notices = await _notices_of(client, alice)
        assert [notice.workbench for notice in notices if isinstance(notice, ZeroRecall)] == [
            f"bench ({str(removed)[:8]})",
            f"bench ({str(current)[:8]})",
        ]

    asyncio.run(scenario())


def test_a_line_counts_no_run_handed_in_after_the_sweep_began(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        _, runs = await _line(hub, alice, 5)
        time.now = runs[-2].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(0), runs)

        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []

    asyncio.run(scenario())


def test_a_line_whose_run_recalled_in_another_instance_stays_silent(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        bob = (await started_instance(client, hub, name="bob")).instance_id
        _, runs = await _line(hub, alice, 5)
        time.now = runs[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(0), runs)
        control.usage[f"http://kinby-{bob}:8787"] = _ran(_recall(0, facts=0), runs[:1], recalled=1)

        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []
        assert await _notified(client, alice) == []

    asyncio.run(scenario())


def test_a_line_notice_clears_once_its_runs_in_the_last_24_hours_drop_below_5(tmp_path):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        line, runs = await _line(hub, alice, 5)
        time.now = runs[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(_recall(0), runs)
        await hub.sweep_recall()
        assert await _notices_of(client, alice) == [_line_zero_recall(hub, line)]

        time.now += timedelta(hours=24, microseconds=1)
        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("runs", "recalled", "facts"),
    [(4, 0, 2), (5, 1, 2), (5, 0, 0)],
    ids=["fewer than 5 runs", "a run recalled a fact", "no live fact"],
)
def test_a_sweep_stays_silent_on_a_line_whose_recall_is_not_zero(tmp_path, runs, recalled, facts):
    async def scenario() -> None:
        control, time = FakeControl(), FakeTime()
        hub = _recall_hub(tmp_path, control, time)
        client = hub_client(hub)
        alice = (await started_instance(client, hub)).instance_id
        _, made = await _line(hub, alice, runs)
        time.now = made[-1].created_at
        control.usage[f"http://kinby-{alice}:8787"] = _ran(
            _recall(0, facts=facts), made, recalled=recalled
        )

        await hub.sweep_recall()

        assert await _notices_of(client, alice) == []
        assert await _notified(client, alice) == []

    asyncio.run(scenario())
