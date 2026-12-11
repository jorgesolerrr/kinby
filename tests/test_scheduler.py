import asyncio
import json
from collections import defaultdict
from datetime import UTC, datetime
from hashlib import sha256
from io import StringIO
from pathlib import Path

import pytest

from kinby.cli import main
from kinby.cli.client import ContractClient
from kinby.cli.repl import run_repl
from kinby.contracts import (
    AcceptedResult,
    CompletionOutcome,
    DeliveryArrival,
    DeliveryId,
    ErrorEnvelope,
    Event,
    MessageDelta,
    RoutineName,
    RoutineOrigin,
    RoutineSummary,
    RoutineTrigger,
    Scope,
    SignalReceived,
    ThreadListResult,
    ThreadTurnRevertPreviewResult,
    TurnCompleted,
    TurnInterrupted,
    TurnStarted,
    UserOrigin,
    is_turn_closing,
)
from kinby.core import snapshots, turns
from kinby.core.dispatcher import (
    ScheduledTurnConfig,
    TurnConfig,
    build_dispatcher,
)
from kinby.core.errors import BudgetExceeded, CodeStepFailed
from kinby.core.events import EventLog
from kinby.core.scheduler import Delivery, SchedulerConfig
from kinby.core.snapshots import SnapshotBoundary, snapshot_ref
from kinby.core.turns import TurnOutcome
from kinby.instance import FeedbackPolicy, ManifestError, load_instance
from kinby.instance.schema import manifest_schema
from tests.helpers import (
    FakeSnapshotStore,
    cannot_restore,
    does_not_park,
    every_event,
    fixed_permission_ceiling,
    fixed_turn_preparation,
    no_routines,
    thread_events,
    turn_config_stub,
    write_events,
)
from tests.test_repl import ApprovalReplRunner
from tests.test_routines import instance_at, routine_file


def test_routine_timezone_defaults_and_schema(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    assert instance.manifest.routines.timezone.key == "UTC"
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write('[routines]\ntimezone = "Europe/Madrid"\n')
    assert load_instance(tmp_path).manifest.routines.timezone.key == "Europe/Madrid"
    assert '"routines"' in json.dumps(manifest_schema())


def test_serve_listen_parses_host_and_port(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    assert instance.manifest.serve is None
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write('[serve]\nlisten = "127.0.0.1:8484"\n')
    loaded = load_instance(tmp_path)
    assert loaded.manifest.serve is not None
    assert loaded.manifest.serve.host == "127.0.0.1"
    assert loaded.manifest.serve.port == 8484


@pytest.mark.parametrize(
    "setting,named",
    [
        ('listen = "not-an-address"', "listen"),
        ('listen = "bad host:8484"', "listen"),
        ('listen = "http://localhost:8484"', "listen"),
        ('listen = "foo/bar:8484"', "listen"),
        ('listen = "localhost:+8484"', "listen"),
        ('listen = "foo..bar:8484"', "listen"),
        ('listen = ".:8484"', "listen"),
        ('listen = "-:8484"', "listen"),
        ('listen = "127.0.0.1:0"', "listen"),
        ('listen = "127.0.0.1:65536"', "listen"),
        ('listen = "127.0.0.1:8484"\nsurprise = true', "surprise"),
    ],
)
def test_invalid_serve_settings_fail_load(tmp_path: Path, setting: str, named: str) -> None:
    instance_at(tmp_path)
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write(f"[serve]\n{setting}\n")
    with pytest.raises(ManifestError, match=named):
        load_instance(tmp_path)


@pytest.mark.parametrize("setting", ['timezone = "Unknown/Zone"', "surprise = true"])
def test_invalid_routine_settings_fail_load(tmp_path: Path, setting: str) -> None:
    instance_at(tmp_path)
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write(f"[routines]\n{setting}\n")
    with pytest.raises(ManifestError, match="routines"):
        load_instance(tmp_path)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class ScriptedRunner:
    restore = cannot_restore
    routine_mode = no_routines
    resume = does_not_park

    async def run(self, turn, context):
        await context.emit(MessageDelta(text="News today\nMore details"))
        return TurnOutcome()


class BodyRecordingRunner(ScriptedRunner):
    """Records the delivery body each turn was handed."""

    def __init__(self) -> None:
        self.bodies: list[str | None] = []

    async def run(self, turn, context):
        self.bodies.append(context.delivery_body)
        return await super().run(turn, context)


def runtime(instance, clock, runner=None, snapshots=None):
    return build_dispatcher(
        instance.manifest.state_dir,
        event_log=EventLog(instance.manifest.state_dir, clock=clock),
        turns=ScheduledTurnConfig(
            TurnConfig(
                fixed_turn_preparation,
                fixed_permission_ceiling,
                runner or ScriptedRunner(),
                snapshots=snapshots,
            ),
            SchedulerConfig(instance, clock),
        ),
    )


async def call(dispatcher, method, **payload):
    return await dispatcher.dispatch(method, payload, set(Scope))


async def events_for(dispatcher, thread_id):
    events = []
    stream = await thread_events(dispatcher, {"thread_id": thread_id}, set(Scope))
    async with asyncio.timeout(3):
        async for event in stream:
            assert isinstance(event, Event)
            events.append(event)
            if is_turn_closing(event.payload):
                break
    await stream.aclose()
    return events


def test_scheduled_fire_through_dispatcher(tmp_path: Path) -> None:
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: 0 9 * * *")
        clock = FakeClock(datetime(2026, 9, 6, 8, 59, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        assert dispatcher.scheduler is not None
        await dispatcher.scheduler.tick()
        listed = await call(dispatcher, "routine.list")
        assert not isinstance(listed, ErrorEnvelope)
        assert listed.routines[0].next_run == datetime(2026, 9, 6, 9, tzinfo=UTC)
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        threads = await call(dispatcher, "thread.list", filter="all")
        assert isinstance(threads, ThreadListResult)
        assert len(threads.threads) == 1
        assert threads.threads[0].title == "news · 2026-09-06 09:01 UTC"
        events = await events_for(dispatcher, threads.threads[0].id)
        assert isinstance(events[0].payload, TurnStarted)
        assert events[0].payload.message == "Read the news."
        assert isinstance(events[0].payload.origin, RoutineOrigin)
        assert events[0].payload.origin.trigger == "scheduled"
        assert isinstance(events[-1].payload, TurnCompleted)
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].last_run.first_line == "News today"
        assert listed.routines[0].next_run == datetime(2026, 9, 7, 9, tzinfo=UTC)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "catch_up,history,expected", [(True, True, 1), (False, True, 0), (True, False, 0)]
)
def test_start_catches_up_once(tmp_path, catch_up, history, expected):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(
            instance, f"description: News\nschedule: 0 9 * * *\ncatch_up: {str(catch_up).lower()}"
        )
        clock = FakeClock(datetime(2026, 9, 3, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        if history:
            accepted = await call(dispatcher, "routine.run", name="news")
            await events_for(dispatcher, accepted.thread_id)
            write_events(
                instance.manifest.state_dir,
                [
                    {**event.model_dump(mode="json"), "timestamp": clock.now.isoformat()}
                    for event in every_event(EventLog(instance.manifest.state_dir))
                ],
            )
        clock.now = datetime(2026, 9, 6, 10, tzinfo=UTC)
        dispatcher = runtime(instance, clock)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.tick()
        threads = await call(dispatcher, "thread.list", filter="all")
        assert len(threads.threads) == int(history) + expected
        if expected:
            listed = await call(dispatcher, "routine.list")
            events = await events_for(dispatcher, listed.routines[0].last_run.thread_id)
            assert events[0].payload.origin.trigger == "catch-up"

    asyncio.run(scenario())


def test_interrupted_scheduled_run_does_not_catch_up_after_restart(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        runner = BlockingRunner()
        dispatcher = runtime(instance, clock, runner)

        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        ticking = asyncio.create_task(dispatcher.scheduler.tick())
        while not (await call(dispatcher, "thread.list", filter="all")).threads:
            await asyncio.sleep(0)
        await dispatcher.scheduler.interrupt()
        await ticking

        write_events(
            instance.manifest.state_dir,
            [
                {**event.model_dump(mode="json"), "timestamp": clock.now.isoformat()}
                for event in every_event(EventLog(instance.manifest.state_dir))
            ],
        )
        clock.now = datetime(2026, 9, 6, 9, 3, tzinfo=UTC)
        restarted = runtime(instance, clock)
        await restarted.scheduler.tick()

        threads = await call(restarted, "thread.list", filter="all")
        assert len(threads.threads) == 1
        listed = await call(restarted, "routine.list")
        assert listed.routines[0].last_run.outcome == "interrupted"
        assert listed.routines[0].next_run == datetime(2026, 9, 6, 9, 4, tzinfo=UTC)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "start,expected",
    [
        ("2026-03-28T03:01:00+00:00", "2026-03-29T01:00:00+00:00"),
        ("2026-10-24T03:01:00+00:00", "2026-10-25T02:00:00+00:00"),
    ],
)
def test_madrid_schedule_across_dst(tmp_path, start, expected):
    async def scenario():
        instance = instance_at(tmp_path)
        with (tmp_path / "kinby.toml").open("a") as f:
            f.write('[routines]\ntimezone = "Europe/Madrid"\n')
        instance = load_instance(tmp_path)
        routine_file(instance, "description: News\nschedule: 0 3 * * *")
        clock = FakeClock(datetime.fromisoformat(start))
        dispatcher = runtime(instance, clock)
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].next_run == datetime.fromisoformat(expected)
        clock.now = datetime.fromisoformat(expected)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1

    asyncio.run(scenario())


def madrid_instance(tmp_path: Path):
    instance_at(tmp_path)
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write('[routines]\ntimezone = "Europe/Madrid"\n')
    return load_instance(tmp_path)


def test_fired_routine_thread_is_titled_with_local_minute(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = madrid_instance(tmp_path)
        routine_file(instance, "description: News\nschedule: 0 9 * * *")
        clock = FakeClock(datetime(2026, 9, 6, 6, 59, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        assert dispatcher.scheduler is not None
        clock.now = datetime(2026, 9, 6, 7, 0, 42, 838099, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        threads = await call(dispatcher, "thread.list", filter="all")
        assert isinstance(threads, ThreadListResult)
        assert [thread.title for thread in threads.threads] == ["news · 2026-09-06 09:00 CEST"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "delivery_id,title",
    [(None, "issues · 2026-09-07 00:30 CEST"), (DeliveryId("delivery-1"), "issues · delivery-1")],
)
def test_delivery_thread_is_titled_with_its_id_or_local_minute(
    tmp_path: Path, delivery_id: DeliveryId | None, title: str
) -> None:
    async def scenario() -> None:
        instance = madrid_instance(tmp_path)
        routine_file(instance, "description: Issues", name="issues")
        clock = FakeClock(datetime(2026, 9, 6, 22, 30, 45, 500000, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        assert dispatcher.scheduler is not None
        await dispatcher.scheduler.receive(
            RoutineName("issues"),
            Delivery(
                headers={},
                content_type="text/plain",
                body="opened",
                delivery_id=delivery_id,
                received_at=clock.now,
            ),
            RoutineTrigger.SIGNAL,
        )
        threads = await call(dispatcher, "thread.list", filter="all")
        assert isinstance(threads, ThreadListResult)
        assert [thread.title for thread in threads.threads] == [title]

    asyncio.run(scenario())


def test_reload_and_invalid_schedules(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nschedule: 0 9 * * *")
        clock = FakeClock(datetime(2026, 9, 6, 8, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        await dispatcher.scheduler.tick()
        path.write_text(path.read_text().replace("0 9", "0 10"))
        clock.now = datetime(2026, 9, 6, 9, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 0
        assert (await call(dispatcher, "routine.list")).routines[0].next_run.hour == 10
        path.write_text(
            path.read_text().replace("description: News", "description: News\nenabled: false")
        )
        clock.now = datetime(2026, 9, 6, 10, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 0
        path.write_text(path.read_text().replace("0 10 * * *", "invalid"))
        listed = await call(dispatcher, "routine.list")
        assert listed.routines == []
        assert len(listed.warnings) == 1

    asyncio.run(scenario())


def test_a_rescheduled_routine_does_not_fire_for_a_time_already_past(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nschedule: 0 9 * * *")
        clock = FakeClock(datetime(2026, 9, 7, 8, 59, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        clock.now = datetime(2026, 9, 7, 9, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 7, 15, tzinfo=UTC)
        path.write_text(path.read_text().replace("0 9 * * *", "0 12 * * *"))

        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].next_run == datetime(2026, 9, 8, 12, tzinfo=UTC)

    asyncio.run(scenario())


def test_a_routine_enabled_days_after_it_was_disabled_does_not_fire_at_once(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nschedule: 0 9 * * *")
        clock = FakeClock(datetime(2026, 9, 7, 8, 59, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        clock.now = datetime(2026, 9, 7, 9, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        await call(dispatcher, "routine.set_enabled", name="news", enabled=False)
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 11, 15, tzinfo=UTC)
        await call(dispatcher, "routine.set_enabled", name="news", enabled=True)

        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].next_run == datetime(2026, 9, 12, 9, tzinfo=UTC)
        assert "enabled: true" in path.read_text()

    asyncio.run(scenario())


def test_a_listed_next_run_is_when_the_routine_fires(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: 0 9 * * *\nenabled: false")
        clock = FakeClock(datetime(2026, 9, 7, 8, 59, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        await call(dispatcher, "routine.set_enabled", name="news", enabled=True)
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].next_run == datetime(2026, 9, 7, 9, tzinfo=UTC)

        clock.now = datetime(2026, 9, 7, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("frontmatter", ["enabled: false\nschedule: 0 9 * * *", "enabled: true"])
def test_manual_and_scopes(tmp_path, frontmatter):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, f"description: News\n{frontmatter}")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)))
        denied = await dispatcher.dispatch("routine.run", {"name": "news"}, {Scope.INSTANCE_READ})
        assert denied.code == "PERMISSION_DENIED"
        missing = await call(dispatcher, "routine.run", name="missing")
        assert missing.code == "NOT_FOUND"
        accepted = await call(dispatcher, "routine.run", name="news")
        assert isinstance(accepted, AcceptedResult)
        assert (await events_for(dispatcher, accepted.thread_id))[
            0
        ].payload.origin.trigger == "manual"
        bare = build_dispatcher(instance.manifest.state_dir)
        for method in ["routine.list", "routine.run"]:
            assert (await call(bare, method)).code == "NOT_FOUND"

    asyncio.run(scenario())


class BlockingRunner(ScriptedRunner):
    def __init__(self):
        self.release = asyncio.Event()

    async def run(self, turn, context):
        await self.release.wait()
        return await super().run(turn, context)


def test_payload_run_returns_while_a_user_turn_runs_and_fires_once(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(
            instance,
            FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)),
            runner,
        )
        assert dispatcher.scheduler is not None
        dispatcher.scheduler.start()
        thread = await call(dispatcher, "thread.create")
        await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")

        async with asyncio.timeout(3):
            received = await call(
                dispatcher,
                "routine.run",
                name="news",
                payload={"body": "later", "content_type": "text/plain"},
            )
        assert isinstance(received, AcceptedResult)

        runner.release.set()
        await events_for(dispatcher, received.thread_id)
        await dispatcher.scheduler.stop()
        await dispatcher.scheduler.drain()

        assert [
            type(event.payload)
            for event in EventLog(instance.manifest.state_dir).thread_events(received.thread_id)
        ] == [SignalReceived, TurnStarted, MessageDelta, TurnCompleted]

    asyncio.run(scenario())


def routine_runs(instance, name="news"):
    """The routine runs that started, oldest first."""
    return [
        event
        for event in every_event(EventLog(instance.manifest.state_dir))
        if isinstance(event.payload, TurnStarted)
        and isinstance(event.payload.origin, RoutineOrigin)
        and event.payload.origin.name == name
    ]


def closed(instance, thread_id):
    events = EventLog(instance.manifest.state_dir).thread_events(thread_id)
    return any(is_turn_closing(event.payload) for event in events)


def closed_turn(instance, turn_id):
    events = EventLog(instance.manifest.state_dir).turn_events(turn_id)
    return any(is_turn_closing(event.payload) for event in events)


def test_a_user_turn_starts_while_a_routine_run_is_live(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        await call(dispatcher, "routine.run", name="news")
        thread = await call(dispatcher, "thread.create")

        started = await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert isinstance(started, AcceptedResult), started
        assert closed(instance, started.thread_id)

    asyncio.run(scenario())


def test_a_routine_runs_by_hand_and_by_schedule_while_user_turns_are_live(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        routine_file(instance, "description: Scan\nschedule: * * * * *", name="scan")
        runner = BlockingRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        for _ in range(2):
            thread = await call(dispatcher, "thread.create")
            await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")

        by_hand = await call(dispatcher, "routine.run", name="news")
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        async with asyncio.timeout(3):
            await dispatcher.scheduler.tick()
        scheduled = routine_runs(instance, "scan")
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert isinstance(by_hand, AcceptedResult), by_hand
        assert [event.payload.origin.trigger for event in scheduled] == [RoutineTrigger.SCHEDULED]

    asyncio.run(scenario())


def test_a_second_routine_fires_while_the_first_ones_run_is_live(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: 1 9 * * *")
        routine_file(instance, "description: Scan\nschedule: 2 9 * * *", name="scan")
        runner = BlockingRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()

        clock.now = datetime(2026, 9, 6, 9, 2, tzinfo=UTC)
        async with asyncio.timeout(3):
            await dispatcher.scheduler.tick()
        [news] = routine_runs(instance)
        news_live = not closed(instance, news.thread_id)
        scan = routine_runs(instance, "scan")
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert news_live
        assert len(scan) == 1

    asyncio.run(scenario())


def test_a_tick_skips_a_routine_whose_run_is_live_and_fires_it_once_that_run_closes(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        runner = BlockingRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()

        clock.now = datetime(2026, 9, 6, 9, 2, tzinfo=UTC)
        async with asyncio.timeout(3):
            await dispatcher.scheduler.tick()
        while_live = len(routine_runs(instance))
        runner.release.set()
        await dispatcher.scheduler.drain()
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert while_live == 1
        assert len(routine_runs(instance)) == 2

    asyncio.run(scenario())


def test_a_delivery_for_a_routine_with_a_live_run_waits_and_starts_after_it(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        await call(dispatcher, "routine.run", name="news")
        received = await call(
            dispatcher,
            "routine.run",
            name="news",
            payload={"body": "later", "content_type": "text/plain"},
        )

        await dispatcher.scheduler.tick()
        while_live = await call(dispatcher, "routine.list")
        runner.release.set()
        await dispatcher.scheduler.drain()
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert isinstance(received, AcceptedResult), received
        assert while_live.routines[0].pending == 1
        assert [
            type(event.payload)
            for event in EventLog(instance.manifest.state_dir).thread_events(received.thread_id)
        ] == [SignalReceived, TurnStarted, MessageDelta, TurnCompleted]

    asyncio.run(scenario())


class ParkingRunner(ApprovalReplRunner):
    """Parks each turn *parks* picks on an approval and holds every other turn until
    released."""

    def __init__(self, parks):
        super().__init__()
        self.parks = parks
        self.release = asyncio.Event()

    async def run(self, turn, context):
        if self.parks(turn):
            return await super().run(turn, context)
        await self.release.wait()
        return TurnOutcome()


@pytest.mark.parametrize("parks", [RoutineOrigin, UserOrigin])
def test_a_parked_approval_is_answered_while_another_thread_runs(tmp_path, parks):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = ParkingRunner(lambda turn: isinstance(turn.origin, parks))
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)

        async def user_turn():
            thread = await call(dispatcher, "thread.create")
            return await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")

        async def routine_run():
            return await call(dispatcher, "routine.run", name="news")

        parking, running = (
            (routine_run, user_turn) if parks is RoutineOrigin else (user_turn, routine_run)
        )
        parked = await parking()
        await runner.parked.wait()
        live = await running()
        answered = await call(
            dispatcher,
            "thread.approval.respond",
            thread_id=parked.thread_id,
            approval_id="11111111-1111-1111-1111-111111111111",
            decision="approve",
        )
        resumed = await events_for(dispatcher, parked.thread_id)
        still_live = not closed(instance, live.thread_id)
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert isinstance(live, AcceptedResult), live
        assert isinstance(answered, AcceptedResult), answered
        assert isinstance(resumed[-1].payload, TurnCompleted)
        assert still_live

    asyncio.run(scenario())


def test_a_parked_run_waits_to_resume_while_its_routine_has_a_live_run(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = ParkingRunner(lambda turn: not runner.parked.is_set())
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        parked = await call(dispatcher, "routine.run", name="news")
        await runner.parked.wait()
        await dispatcher.scheduler.drain()
        live = await call(dispatcher, "routine.run", name="news")
        answer = {
            "thread_id": parked.thread_id,
            "approval_id": "11111111-1111-1111-1111-111111111111",
            "decision": "approve",
        }

        refused = await call(dispatcher, "thread.approval.respond", **answer)
        runner.release.set()
        await dispatcher.scheduler.drain()
        answered = await call(dispatcher, "thread.approval.respond", **answer)
        resumed = await events_for(dispatcher, parked.thread_id)

        assert isinstance(live, AcceptedResult), live
        assert refused.code == "THREAD_BUSY" and refused.retryable
        assert refused.message == (
            f'Routine "news" is already running on thread "{live.thread_id}", so this answer was '
            "not taken. Try again when that run finishes."
        )
        assert isinstance(answered, AcceptedResult), answered
        assert isinstance(resumed[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_a_turn_in_a_live_routine_runs_thread_is_refused_and_not_taken(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        run = await call(dispatcher, "routine.run", name="news")

        refused = await call(dispatcher, "thread.turn.start", thread_id=run.thread_id, message="Hi")
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert refused.code == "THREAD_BUSY" and refused.retryable
        assert refused.message == (
            f'Thread "{run.thread_id}" already has a running turn, so this one was not taken. '
            "Send it again when that turn finishes."
        )
        assert [
            event.payload.message
            for event in EventLog(instance.manifest.state_dir).thread_events(run.thread_id)
            if isinstance(event.payload, TurnStarted)
        ] == ["Read the news."]

    asyncio.run(scenario())


def test_a_routine_does_not_run_twice_at_once_by_hand(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        run = await call(dispatcher, "routine.run", name="news")

        refused = await call(dispatcher, "routine.run", name="news")
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert refused.code == "THREAD_BUSY" and refused.retryable
        assert refused.message == (
            f'Routine "news" is already running on thread "{run.thread_id}", so this run was not '
            "taken. Try again when that run finishes."
        )
        assert len(routine_runs(instance)) == 1

    asyncio.run(scenario())


def test_no_routine_starts_while_a_revert_runs_and_a_tick_waits_for_it(tmp_path):
    from tests.test_turn_snapshots import BlockingRestoreSnapshotStore

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        snapshots = BlockingRestoreSnapshotStore()
        dispatcher = runtime(instance, clock, snapshots=snapshots)
        await dispatcher.scheduler.tick()
        thread = await call(dispatcher, "thread.create")
        done = await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")
        await events_for(dispatcher, thread.id)
        reverting = asyncio.create_task(
            call(dispatcher, "thread.turn.revert", thread_id=thread.id, turn_id=done.turn_id)
        )
        await asyncio.wait_for(snapshots.entered.wait(), timeout=3)

        refused = await call(dispatcher, "routine.run", name="news")
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        ticking = asyncio.create_task(dispatcher.scheduler.tick())
        for _ in range(20):
            await asyncio.sleep(0)
        waited = not ticking.done()
        while_reverting = routine_runs(instance)
        snapshots.release.set()
        reverted = await reverting
        async with asyncio.timeout(3):
            await ticking
        await dispatcher.scheduler.drain()

        assert refused.code == "INSTANCE_BUSY" and refused.retryable
        assert waited and while_reverting == []
        assert isinstance(reverted, AcceptedResult), reverted
        assert len(routine_runs(instance)) == 1

    asyncio.run(scenario())


class HoldingRunner(ScriptedRunner):
    """Holds routine turns and turns asked to "Hold" until released, and runs the rest through."""

    def __init__(self):
        self.release = asyncio.Event()

    async def run(self, turn, context):
        if isinstance(turn.origin, RoutineOrigin) or turn.message == "Hold":
            await self.release.wait()
        return await super().run(turn, context)


async def revert_target(dispatcher):
    thread = await call(dispatcher, "thread.create")
    done = await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")
    await events_for(dispatcher, thread.id)
    return done


@pytest.mark.parametrize("method", ["thread.turn.revert", "thread.turn.revert.preview"])
def test_a_revert_with_only_routine_runs_in_its_way_is_refused_and_lists_them(tmp_path, method):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        routine_file(instance, "description: Scan", name="scan")
        runner = HoldingRunner()
        snapshots = FakeSnapshotStore()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner, snapshots)
        done = await revert_target(dispatcher)
        news, scan = [await call(dispatcher, "routine.run", name=name) for name in ("news", "scan")]

        refused = await call(dispatcher, method, thread_id=done.thread_id, turn_id=done.turn_id)
        live = [not closed(instance, run.thread_id) for run in (news, scan)]
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert refused.code == "ROUTINES_RUNNING", refused
        assert refused.message == (
            f'Routine runs are in the way of the revert: "news" on thread "{news.thread_id}", '
            f'"scan" on thread "{scan.thread_id}". Revert with interrupt_routines to interrupt '
            "them first."
        )
        assert live == [True, True]
        assert snapshots.restored == snapshots.restore_previews == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "method,result",
    [
        ("thread.turn.revert", AcceptedResult),
        ("thread.turn.revert.preview", ThreadTurnRevertPreviewResult),
    ],
)
def test_a_revert_interrupts_the_routine_runs_in_its_way_and_they_fire_again(
    tmp_path, method, result
):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        routine_file(instance, "description: Scan", name="scan")
        runner = HoldingRunner()
        snapshots = FakeSnapshotStore()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner, snapshots)
        await dispatcher.scheduler.tick()
        done = await revert_target(dispatcher)
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        [news] = routine_runs(instance)
        scan = await call(dispatcher, "routine.run", name="scan")

        async with asyncio.timeout(3):
            reverted = await call(
                dispatcher,
                method,
                thread_id=done.thread_id,
                turn_id=done.turn_id,
                interrupt_routines=True,
            )
            ends = [
                (await events_for(dispatcher, thread_id))[-1]
                for thread_id in (news.thread_id, scan.thread_id)
            ]
        runner.release.set()
        clock.now = datetime(2026, 9, 6, 9, 2, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert isinstance(reverted, result), reverted
        assert [type(end.payload) for end in ends] == [TurnInterrupted, TurnInterrupted]
        assert len(routine_runs(instance)) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["thread.turn.revert", "thread.turn.revert.preview"])
@pytest.mark.parametrize("interrupt_routines", [False, True])
def test_a_revert_with_a_user_turn_in_its_way_is_refused_and_names_its_thread(
    tmp_path, method, interrupt_routines
):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = HoldingRunner()
        snapshots = FakeSnapshotStore()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner, snapshots)
        done = await revert_target(dispatcher)
        run = await call(dispatcher, "routine.run", name="news")
        thread = await call(dispatcher, "thread.create")
        holding = await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hold")

        refused = await call(
            dispatcher,
            method,
            thread_id=done.thread_id,
            turn_id=done.turn_id,
            interrupt_routines=interrupt_routines,
        )
        live = [not closed(instance, started.thread_id) for started in (holding, run)]
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert refused.code == "INSTANCE_BUSY", refused
        assert refused.message == (
            f'Thread "{holding.thread_id}" has a turn running or waiting, so the revert was not '
            "taken. Wait for it to finish before reverting."
        )
        assert live == [True, True]
        assert snapshots.restored == snapshots.restore_previews == []

    asyncio.run(scenario())


class RoutineByRoutineRunner(HoldingRunner):
    """Holds each routine's turns until that routine is released, and turns asked to "Hold"
    until release."""

    def __init__(self):
        super().__init__()
        self.routines = defaultdict(asyncio.Event)

    async def run(self, turn, context):
        if isinstance(turn.origin, RoutineOrigin):
            await self.routines[turn.origin.name].wait()
            return await ScriptedRunner.run(self, turn, context)
        return await super().run(turn, context)


class HeldCaptureSnapshots(FakeSnapshotStore):
    """Holds the capture of one ref until released."""

    def __init__(self):
        super().__init__()
        self.held = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def capture(self, ref):
        if ref == self.held:
            self.entered.set()
            await self.release.wait()
        return await super().capture(ref)


def test_a_revert_never_interrupts_a_user_turn_started_while_it_interrupts_routines(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        routine_file(instance, "description: Scan", name="scan")
        runner = RoutineByRoutineRunner()
        snapshots = HeldCaptureSnapshots()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner, snapshots)
        done = await revert_target(dispatcher)
        news, scan = [await call(dispatcher, "routine.run", name=name) for name in ("news", "scan")]
        snapshots.held = snapshot_ref(news.thread_id, news.turn_id, SnapshotBoundary.AFTER)

        async with asyncio.timeout(3):
            reverting = asyncio.create_task(
                call(
                    dispatcher,
                    "thread.turn.revert",
                    thread_id=done.thread_id,
                    turn_id=done.turn_id,
                    interrupt_routines=True,
                )
            )
            await snapshots.entered.wait()
            runner.routines["scan"].set()
            await events_for(dispatcher, scan.thread_id)
            user = await call(
                dispatcher, "thread.turn.start", thread_id=scan.thread_id, message="Hold"
            )
            snapshots.release.set()
            refused = await reverting
        live = not closed_turn(instance, user.turn_id)
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert isinstance(user, AcceptedResult), user
        assert refused.code == "INSTANCE_BUSY", refused
        assert f'Thread "{scan.thread_id}"' in refused.message
        assert live
        assert snapshots.restored == []

    asyncio.run(scenario())


class StubbornRoutineRunner(HoldingRunner):
    """Runs routine turns until cancelled, then swallows the cancellation until stopped."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.stop = asyncio.Event()

    async def run(self, turn, context):
        if isinstance(turn.origin, RoutineOrigin):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.stop.wait()
            return TurnOutcome()
        return await super().run(turn, context)


def test_a_revert_waits_out_no_routine_run_that_has_not_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(turns, "_SETTLE_SECONDS", 0.01)

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = StubbornRoutineRunner()
        snapshots = FakeSnapshotStore()
        dispatcher = runtime(
            instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner, snapshots
        )
        done = await revert_target(dispatcher)
        run = await call(dispatcher, "routine.run", name="news")

        def revert():
            return call(
                dispatcher,
                "thread.turn.revert",
                thread_id=done.thread_id,
                turn_id=done.turn_id,
                interrupt_routines=True,
            )

        async with asyncio.timeout(3):
            await runner.started.wait()
            refused = await revert()
            restored_while_running = list(snapshots.restored)
            runner.stop.set()
            while isinstance(reverted := await revert(), ErrorEnvelope):
                await asyncio.sleep(0)

        assert refused.code == "INSTANCE_BUSY" and refused.retryable, refused
        assert refused.message == (
            f'The turn interrupted on thread "{run.thread_id}" has not stopped yet, so the '
            "revert was not taken. Revert again once it stops."
        )
        assert restored_while_running == []
        assert isinstance(reverted, AcceptedResult), reverted

    asyncio.run(scenario())


@pytest.mark.parametrize("answer", ["y", "n"])
def test_repl_revert_offers_to_interrupt_the_routine_runs_in_its_way(tmp_path, answer):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = HoldingRunner()
        snapshots = FakeSnapshotStore()
        dispatcher = runtime(
            instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner, snapshots
        )
        done = await revert_target(dispatcher)
        run = await call(dispatcher, "routine.run", name="news")
        stdout, stderr = StringIO(), StringIO()

        async with asyncio.timeout(3):
            exit_code = await run_repl(
                ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
                done.thread_id,
                feedback=FeedbackPolicy.OFF,
                stdin=StringIO(f"/revert\n{answer}\ny\n"),
                stdout=stdout,
                stderr=stderr,
            )
        live = not closed(instance, run.thread_id)
        runner.release.set()
        await dispatcher.scheduler.drain()

        assert exit_code == 0
        assert stderr.getvalue().startswith("ROUTINES_RUNNING: Routine runs are in the way")
        assert "> Interrupt them to preview the revert? [y/N] " in stdout.getvalue()
        if answer == "y":
            assert not live
            assert f"Workspace reverted to before {done.turn_id}.\n" in stdout.getvalue()
            assert len(snapshots.restored) == 1
        else:
            assert live
            assert snapshots.restored == snapshots.restore_previews == []

    asyncio.run(scenario())


def test_stopping_interrupts_every_live_routine_run(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        routine_file(instance, "description: Scan", name="scan")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner)
        runs = [await call(dispatcher, "routine.run", name=name) for name in ("news", "scan")]

        async with asyncio.timeout(3):
            await dispatcher.scheduler.interrupt()
            ends = [(await events_for(dispatcher, run.thread_id))[-1] for run in runs]

        assert [type(end.payload) for end in ends] == [TurnInterrupted, TurnInterrupted]

    asyncio.run(scenario())


class FailingRunner(ScriptedRunner):
    def __init__(self):
        self.result: Exception | TurnOutcome = CodeStepFailed("feed unavailable")

    async def run(self, turn, context):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_failure_notices_disable_and_restart(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(
            instance,
            "description: News\nschedule: * * * * *\nenabled: true",
            "Keep this body.\nenabled: true",
        )
        original = path.read_text()
        runner = FailingRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner)
        for count in range(1, 11):
            accepted = await call(dispatcher, "routine.run", name="news")
            await events_for(dispatcher, accepted.thread_id)
            await dispatcher.scheduler.drain()
            listed = (await call(dispatcher, "routine.list")).routines[0]
            assert listed.failure_count == count
            assert len(listed.notices) == (1 if count < 10 else 2)
            assert "feed unavailable" in listed.notices[-1].message
        assert not listed.enabled
        assert listed.notices[-1].kind == "disabled"
        assert path.read_text() == original.replace("enabled: true", "enabled: false", 1)
        clock.now = datetime(2026, 9, 6, 10, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 10
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        assert (await call(dispatcher, "routine.list")).routines[0].failure_count == 10
        assert len((await call(dispatcher, "routine.list")).routines[0].notices) == 2
        runner.result = TurnOutcome()
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        listed = (await call(dispatcher, "routine.list")).routines[0]
        assert listed.failure_count == 0 and not listed.enabled
        path.write_text(original)
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        assert path.read_text() == original
        assert (await call(dispatcher, "routine.list")).routines[0].enabled

    asyncio.run(scenario())


def test_failed_signal_firings_disable_routine_at_ten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        routine_file(
            instance,
            "description: Issues\nenabled: true\nsignal:\n  secret: SIGNAL_SECRET",
        )
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, FailingRunner())
        assert dispatcher.scheduler is not None
        for count in range(1, 11):
            await call(
                dispatcher,
                "routine.run",
                name="news",
                payload={"body": str(count), "content_type": "text/plain"},
            )
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.drain()
            listed = await call(dispatcher, "routine.list")
            assert not isinstance(listed, ErrorEnvelope)
            assert listed.routines[0].failure_count == count

        assert not listed.routines[0].enabled
        assert listed.routines[0].notices[-1].kind == "disabled"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [CodeStepFailed("code broke"), RuntimeError("model broke"), BudgetExceeded("tokens", 5)],
)
def test_failure_count_ignores_no_work_and_resets_on_work(tmp_path, failure):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = FailingRunner()
        runner.result = failure
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)

        async def fire():
            accepted = await call(dispatcher, "routine.run", name="news")
            await events_for(dispatcher, accepted.thread_id)
            await dispatcher.scheduler.drain()
            return (await call(dispatcher, "routine.list")).routines[0]

        assert (await fire()).failure_count == 1
        runner.result = TurnOutcome(outcome=CompletionOutcome.NO_WORK)
        assert (await fire()).failure_count == 1
        runner.result = failure
        assert (await fire()).failure_count == 2
        runner.result = TurnOutcome()
        assert (await fire()).failure_count == 0
        runner.result = failure
        listed = await fire()
        assert listed.failure_count == 1
        assert len(listed.notices) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("signalled", [False, True])
def test_a_completed_intake_firing_resets_the_failure_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signalled: bool
) -> None:
    async def scenario() -> None:
        frontmatter = "description: Intake"
        if signalled:
            monkeypatch.setenv("SIGNAL_SECRET", "secret")
            frontmatter += "\nsignal:\n  secret: SIGNAL_SECRET"
        instance = instance_at(tmp_path)
        routine_file(instance, frontmatter)
        runner = FailingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        assert dispatcher.scheduler is not None

        async def fire(result: Exception | TurnOutcome) -> RoutineSummary:
            assert dispatcher.scheduler is not None
            runner.result = result
            payload = {"body": "opened", "content_type": "text/plain"} if signalled else None
            await call(dispatcher, "routine.run", name="news", payload=payload)
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.drain()
            listed = await call(dispatcher, "routine.list")
            assert not isinstance(listed, ErrorEnvelope)
            return listed.routines[0]

        for _ in range(9):
            await fire(CodeStepFailed("workbench restarting"))
        listed = await fire(TurnOutcome(outcome=CompletionOutcome.NO_WORK, intake=True))
        assert listed.last_run is not None and listed.last_run.outcome == "no-work"
        assert listed.failure_count == 0
        listed = await fire(CodeStepFailed("workbench restarting"))
        assert listed.enabled and listed.failure_count == 1
        assert [notice.kind for notice in listed.notices] == ["first-failure", "first-failure"]
        for _ in range(9):
            listed = await fire(CodeStepFailed("workbench restarting"))
        assert not listed.enabled and listed.notices[-1].kind == "disabled"

    asyncio.run(scenario())


def test_worker_fires_and_drains(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        dispatcher.scheduler.start()
        await asyncio.sleep(0)
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        dispatcher.scheduler.schedule()
        async with asyncio.timeout(3):
            while not (await call(dispatcher, "thread.list", filter="all")).threads:
                await asyncio.sleep(0)
        await dispatcher.scheduler.stop()
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].last_run.outcome == "work"

    asyncio.run(scenario())


def test_cli_routine_list_shows_signal_path_auth_and_pending(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    routine_file(
        instance,
        """description: GitHub issues
signal:
  secret: GITHUB_WEBHOOK_SECRET""",
    )

    async def record_deliveries() -> None:
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)))
        assert dispatcher.scheduler is not None
        for body in ("opened", "labeled"):
            await dispatcher.scheduler.receive(
                RoutineName("news"),
                Delivery(
                    headers={},
                    content_type="text/plain",
                    body=body,
                    received_at=datetime(2026, 9, 6, 9, tzinfo=UTC),
                ),
                RoutineTrigger.SIGNAL,
            )

    asyncio.run(record_deliveries())
    assert main(["routine", "list", "--instance", str(tmp_path)]) == 0
    assert capsys.readouterr().out == (
        "name\tschedule\tenabled\tlast run\tnext run\tsignal\tauth\tpending\n"
        "news\tnone\tenabled\tnone\tnone\t/signals/news\ttoken\t2\n"
    )


def test_receive_records_delivery_and_drops_repeated_id(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: Issues", name="issues")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        assert dispatcher.scheduler is not None
        delivery = Delivery(
            headers={"content-type": "application/json"},
            content_type="application/json",
            body='{"action":"opened"}',
            delivery_id=DeliveryId("delivery-1"),
            received_at=clock.now,
        )

        accepted = await dispatcher.scheduler.receive(
            RoutineName("issues"), delivery, RoutineTrigger.SIGNAL
        )
        repeated = await dispatcher.scheduler.receive(
            RoutineName("issues"), delivery, RoutineTrigger.SIGNAL
        )

        assert not accepted.repeated
        assert repeated.repeated
        assert repeated.accepted == accepted.accepted
        threads = await call(dispatcher, "thread.list", filter="all")
        assert isinstance(threads, ThreadListResult)
        assert [(thread.id, thread.title) for thread in threads.threads] == [
            (accepted.accepted.thread_id, "issues · delivery-1")
        ]
        event_log = EventLog(instance.manifest.state_dir)
        events = event_log.thread_events(accepted.accepted.thread_id)
        assert len(events) == 1
        assert events[0].turn_id == accepted.accepted.turn_id
        assert events[0].sequence == accepted.accepted.sequence
        assert events[0].payload == SignalReceived(
            origin=RoutineOrigin(
                name=RoutineName("issues"),
                trigger=RoutineTrigger.SIGNAL,
                delivery_id=DeliveryId("delivery-1"),
            ),
            delivery=DeliveryArrival(
                delivery_id=DeliveryId("delivery-1"),
                content_type="application/json",
                size=19,
                sha256=sha256(b'{"action":"opened"}').hexdigest(),
                headers={},
                action="opened",
                received_at=clock.now,
            ),
        )
        assert event_log.waiting_body(accepted.accepted.turn_id) == '{"action":"opened"}'

    asyncio.run(scenario())


def test_routine_list_counts_pending_deliveries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        routine_file(
            instance,
            "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
            name="issues",
        )
        routine_file(instance, "description: Digest", name="digest")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        assert dispatcher.scheduler is not None
        for body in ("opened", "labeled"):
            await dispatcher.scheduler.receive(
                RoutineName("issues"),
                Delivery(
                    headers={},
                    content_type="text/plain",
                    body=body,
                    received_at=clock.now,
                ),
                RoutineTrigger.SIGNAL,
            )

        listed = await call(dispatcher, "routine.list")
        assert not isinstance(listed, ErrorEnvelope)
        assert {routine.name: routine.pending for routine in listed.routines} == {
            "digest": 0,
            "issues": 2,
        }

    asyncio.run(scenario())


def test_a_delivery_waits_across_a_restart_and_its_turn_is_handed_its_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        routine_file(
            instance,
            "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
            name="issues",
        )
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        runner = BlockingRunner()
        dispatcher = runtime(instance, clock, runner)
        assert dispatcher.scheduler is not None
        await call(dispatcher, "routine.run", name="issues")
        await call(
            dispatcher,
            "routine.run",
            name="issues",
            payload={"body": "opened", "content_type": "text/plain"},
        )
        received = next(
            event
            for event in every_event(EventLog(instance.manifest.state_dir))
            if isinstance(event.payload, SignalReceived)
        )
        runner.release.set()
        await dispatcher.scheduler.drain()

        restarted_runner = BodyRecordingRunner()
        restarted = runtime(instance, clock, restarted_runner)
        assert restarted.scheduler is not None
        await restarted.scheduler.tick()
        await restarted.scheduler.drain()

        event_log = EventLog(instance.manifest.state_dir)
        events = event_log.thread_events(received.thread_id)
        assert [type(event.payload) for event in events] == [
            SignalReceived,
            TurnStarted,
            MessageDelta,
            TurnCompleted,
        ]
        assert {event.turn_id for event in events} == {received.turn_id}
        assert restarted_runner.bodies == ["opened"]
        assert event_log.waiting_body(received.turn_id) is None
        assert isinstance(received.payload, SignalReceived)
        started = events[1].payload
        assert isinstance(started, TurnStarted)
        assert started.message == received.payload.delivery.reference
        assert started.origin == RoutineOrigin(
            name=RoutineName("issues"), trigger=RoutineTrigger.SIGNAL
        )
        listed = await call(restarted, "routine.list")
        assert not isinstance(listed, ErrorEnvelope)
        assert listed.routines[0].pending == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "delivery_time,expected",
    [
        (
            datetime(2026, 9, 6, 9, 1, tzinfo=UTC),
            [RoutineTrigger.SCHEDULED, RoutineTrigger.SIGNAL],
        ),
        (
            datetime(2026, 9, 6, 8, 58, tzinfo=UTC),
            [RoutineTrigger.SIGNAL, RoutineTrigger.SCHEDULED],
        ),
    ],
)
def test_scheduler_fires_oldest_ready_work_one_per_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delivery_time: datetime,
    expected: list[RoutineTrigger],
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        routine_file(
            instance,
            "description: Schedule\nschedule: 0 9 * * *",
            name="scheduled",
        )
        routine_file(
            instance,
            "description: Delivery\nsignal:\n  secret: SIGNAL_SECRET",
            name="issues",
        )
        clock = FakeClock(datetime(2026, 9, 6, 8, 59, tzinfo=UTC))
        runner = BlockingRunner()
        dispatcher = runtime(instance, clock, runner)
        assert dispatcher.scheduler is not None
        await call(dispatcher, "routine.run", name="issues")
        clock.now = delivery_time
        await call(
            dispatcher,
            "routine.run",
            name="issues",
            payload={"body": "opened", "content_type": "text/plain"},
        )
        runner.release.set()
        await dispatcher.scheduler.drain()
        clock.now = datetime(2026, 9, 6, 9, 2, tzinfo=UTC)

        observed = []
        for _ in range(2):
            await dispatcher.scheduler.tick()
            started = [
                event.payload
                for event in every_event(EventLog(instance.manifest.state_dir))
                if isinstance(event.payload, TurnStarted)
                and isinstance(event.payload.origin, RoutineOrigin)
                and event.payload.origin.trigger is not RoutineTrigger.MANUAL
            ]
            assert len(started) == len(observed) + 1
            origin = started[-1].origin
            assert isinstance(origin, RoutineOrigin)
            observed.append(origin.trigger)

        assert observed == expected

    asyncio.run(scenario())


def test_scheduler_fires_every_pending_delivery_in_receipt_order(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        routine_file(instance, "description: Issues", name="issues")
        runner = BlockingRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(
            instance,
            clock,
            runner,
        )
        assert dispatcher.scheduler is not None
        running = await call(dispatcher, "routine.run", name="news")
        assert isinstance(running, AcceptedResult)
        for name, body, minute in (
            ("news", "first", 2),
            ("issues", "second", 1),
            ("news", "third", 0),
        ):
            clock.now = datetime(2026, 9, 6, 9, minute, tzinfo=UTC)
            await call(
                dispatcher,
                "routine.run",
                name=name,
                payload={"body": body, "content_type": "text/plain"},
            )

        received = [
            event
            for event in every_event(EventLog(instance.manifest.state_dir))
            if isinstance(event.payload, SignalReceived)
        ]
        assert len(received) == 3

        runner.release.set()
        await dispatcher.scheduler.drain()

        for _ in received:
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.drain()

        assert [
            event.thread_id
            for event in every_event(EventLog(instance.manifest.state_dir))
            if isinstance(event.payload, TurnStarted)
            and isinstance(event.payload.origin, RoutineOrigin)
            and event.payload.origin.trigger is RoutineTrigger.SIGNAL
        ] == [item.thread_id for item in received]

    asyncio.run(scenario())


def test_a_capture_that_cannot_finish_starts_its_turn_without_it_and_the_next_delivery_starts(
    tmp_path, monkeypatch
):
    """A snapshot git that never finishes holds neither the turn's claim nor the pass (#1567)."""

    async def scenario():
        monkeypatch.setattr(snapshots, "_GIT_SECONDS", 0.5)
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        store = await snapshots.WorkspaceSnapshots.open(
            instance.manifest.state_dir, workspace, enabled=True
        )
        runner = BlockingRunner()
        dispatcher = runtime(
            instance, FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC)), runner, store
        )
        assert dispatcher.scheduler is not None
        await call(dispatcher, "routine.run", name="news")
        deliveries = [
            await call(
                dispatcher,
                "routine.run",
                name="news",
                payload={"body": body, "content_type": "text/plain"},
            )
            for body in ("first", "second")
        ]
        runner.release.set()
        await dispatcher.scheduler.drain()
        spawn = asyncio.create_subprocess_exec
        stalls = [True]

        async def stalling_once(program, *arguments, **options):
            if stalls:
                stalls.pop()
                return await spawn("sleep", "30", **options)
            return await spawn(program, *arguments, **options)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", stalling_once)
        async with asyncio.timeout(20):
            for _ in deliveries:
                await dispatcher.scheduler.tick()
                await dispatcher.scheduler.drain()

        started = [
            next(
                event.payload
                for event in EventLog(instance.manifest.state_dir).thread_events(delivery.thread_id)
                if isinstance(event.payload, TurnStarted)
            )
            for delivery in deliveries
        ]
        assert not stalls
        assert started[0].snapshot is None
        assert started[1].snapshot is not None

    asyncio.run(scenario())


def test_cli_routine_list_and_no_work_run(tmp_path, capsys):
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News\nenabled: false")
    (path.parent / "run.py").write_text(
        "from kinby.plugins import tool\n@tool(write=False)\n"
        'def fetch() -> None:\n    """Fetch news."""\n    return None\n'
    )
    assert main(["routine", "list", "--instance", str(tmp_path)]) == 0
    assert "news" in capsys.readouterr().out
    assert main(["routine", "run", "news", "--instance", str(tmp_path)]) == 0
    capsys.readouterr()
    assert main(["routine", "list", "--instance", str(tmp_path)]) == 0
    output = capsys.readouterr().out
    assert "disabled" in output and "no-work" in output


def test_cli_routine_run_serves_the_hub_socket_to_what_the_routine_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("KINBY_CONTROL_TOKEN", "ctl")
    monkeypatch.setenv("KINBY_HUB_URL", "ws://127.0.0.1:1/route")
    monkeypatch.setenv("KINBY_HUB_SCOPES", "hub:read,hub:home")
    seen = tmp_path / "seen"
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News\nenabled: false")
    (path.parent / "run.py").write_text(
        "import os\nfrom kinby.plugins import tool\n@tool(write=False)\n"
        'def fetch() -> None:\n    """Fetch news."""\n'
        f"    open({str(seen)!r}, 'w').write(os.environ.get('KINBY_HUB_SOCKET', ''))\n"
    )

    assert main(["routine", "run", "news", "--instance", str(tmp_path)]) == 0

    assert seen.read_text().endswith("hub.sock")


def test_cli_parked_routine_reports_non_success(tmp_path, capsys, monkeypatch):
    from importlib import import_module

    from tests.test_repl import ApprovalReplRunner

    instance_path = tmp_path / "instance with spaces"
    instance_path.mkdir()
    instance = instance_at(instance_path)
    routine_file(instance, "description: News\nmode: ask")
    monkeypatch.setattr(
        import_module("kinby.core.runtime"),
        "turn_config",
        turn_config_stub(
            lambda: TurnConfig(
                fixed_turn_preparation, fixed_permission_ceiling, ApprovalReplRunner()
            )
        ),
    )
    assert main(["routine", "run", "news", "--instance", str(instance_path)]) == 1
    output = capsys.readouterr()
    assert "thread:" in output.out
    thread_id = output.out.splitlines()[0].removeprefix("thread: ")
    assert (
        f"Resume with: kinby repl --thread {thread_id} --instance '{instance_path}'\n"
    ) in output.out
    assert "parked" in output.err and "approval" in output.err
    events = every_event(EventLog(instance.manifest.state_dir))
    assert not any(isinstance(event.payload, TurnInterrupted) for event in events)


def test_a_routine_runs_while_a_user_turn_is_parked_after_a_restart(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        clock = FakeClock(datetime(2026, 9, 6, tzinfo=UTC))
        runner = ApprovalReplRunner()
        dispatcher = runtime(instance, clock, runner)
        user = await call(dispatcher, "thread.create")
        await call(dispatcher, "thread.turn.start", thread_id=user.id, message="Note this")
        await runner.parked.wait()
        restarted = runtime(instance, clock)

        accepted = await call(restarted, "routine.run", name="news")
        await restarted.scheduler.drain()

        assert isinstance(accepted, AcceptedResult), accepted
        assert closed(instance, accepted.thread_id)

    asyncio.run(scenario())


def test_repl_starts_a_turn_while_a_routine_runs_and_shows_routines(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = BlockingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        await call(dispatcher, "routine.run", name="news")
        thread = await call(dispatcher, "thread.create")
        stdout, stderr = StringIO(), StringIO()
        repl = asyncio.create_task(
            run_repl(
                ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
                thread.id,
                feedback=FeedbackPolicy.OFF,
                stdin=StringIO("Hello\n/routines\n"),
                stdout=stdout,
                stderr=stderr,
            )
        )
        async with asyncio.timeout(3):
            while not EventLog(instance.manifest.state_dir).thread_events(thread.id):
                await asyncio.sleep(0)
        runner.release.set()
        assert await repl == 0
        assert "INSTANCE_BUSY" not in stderr.getvalue()
        starts = [
            event.payload
            for event in EventLog(instance.manifest.state_dir).thread_events(thread.id)
            if isinstance(event.payload, TurnStarted)
        ]
        assert [started.message for started in starts] == ["Hello"]
        assert "News today" in stdout.getvalue()
        assert "news" in stdout.getvalue()

    asyncio.run(scenario())


def test_repl_shows_pending_deliveries_only_for_signal_routines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nsignal:\n  secret: SIGNAL_SECRET")
        untouched = instance.path / "routines" / "untouched" / "ROUTINE.md"
        untouched.parent.mkdir(parents=True)
        untouched.write_text("---\ndescription: Untouched\n---\nWait.\n")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)))
        accepted = await call(dispatcher, "routine.run", name="news")
        await events_for(dispatcher, accepted.thread_id)
        write_events(
            instance.manifest.state_dir,
            [
                {**event.model_dump(mode="json"), "timestamp": "2026-09-06T09:00:00+00:00"}
                for event in every_event(EventLog(instance.manifest.state_dir))
            ],
        )
        assert dispatcher.scheduler is not None
        for body in ("opened", "labeled"):
            await dispatcher.scheduler.receive(
                RoutineName("news"),
                Delivery(
                    headers={},
                    content_type="text/plain",
                    body=body,
                    received_at=datetime(2026, 9, 6, 9, tzinfo=UTC),
                ),
                RoutineTrigger.SIGNAL,
            )
        thread = await call(dispatcher, "thread.create")
        stdout = StringIO()

        exit_code = await run_repl(
            ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
            thread.id,
            feedback=FeedbackPolicy.OFF,
            stdin=StringIO(),
            stdout=stdout,
            stderr=StringIO(),
        )

        assert exit_code == 0
        assert stdout.getvalue() == (
            'Routine "news": 2026-09-06T09:00:00+00:00, work, News today, 2 pending\n'
            'Routine "untouched": never ran.\n'
            "> "
        )

    asyncio.run(scenario())


def test_repl_startup_names_the_thread_for_a_parked_routine(tmp_path: Path) -> None:
    from tests.test_repl import ApprovalReplRunner

    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = ApprovalReplRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        accepted = await call(dispatcher, "routine.run", name="news")
        await asyncio.wait_for(runner.parked.wait(), timeout=1)
        await dispatcher.scheduler.drain()
        thread = await call(dispatcher, "thread.create")
        stdout = StringIO()

        exit_code = await run_repl(
            ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
            thread.id,
            feedback=FeedbackPolicy.OFF,
            stdin=StringIO(),
            stdout=stdout,
            stderr=StringIO(),
        )

        assert exit_code == 0
        assert f", parked on thread {accepted.thread_id}\n" in stdout.getvalue()

    asyncio.run(scenario())


def test_repl_answers_a_parked_routine_approval_before_input(tmp_path: Path) -> None:
    from kinby.contracts import ApprovalDecision
    from kinby.core.turns import ApprovalAnswer
    from tests.test_repl import ApprovalReplRunner

    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = ApprovalReplRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        accepted = await call(dispatcher, "routine.run", name="news")
        await asyncio.wait_for(runner.parked.wait(), timeout=1)
        await dispatcher.scheduler.drain()
        listed = await call(dispatcher, "routine.list")
        started_at = listed.routines[0].last_run.started_at.isoformat()
        stdout = StringIO()
        stderr = StringIO()

        exit_code = await asyncio.wait_for(
            run_repl(
                ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
                accepted.thread_id,
                feedback=FeedbackPolicy.OFF,
                stdin=StringIO("y\n"),
                stdout=stdout,
                stderr=stderr,
            ),
            timeout=1,
        )

        assert exit_code == 0
        assert runner.answers == [ApprovalAnswer(ApprovalDecision.APPROVE)]
        assert stdout.getvalue() == (
            f'Routine "news": {started_at}, parked on thread {accepted.thread_id}\n'
            'Approve write_note {"note": "remember me"} under rule "mode.ask.write"? '
            "[y/n or a reason to deny] "
            '[tool.call] write_note {"note": "remember me"}\n'
            "[tool.result] write_note (ok): remember me\nDone\n> "
        )
        assert stderr.getvalue() == ""

    asyncio.run(scenario())


def test_repl_startup_shows_a_routines_first_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        dispatcher = runtime(
            instance,
            FakeClock(datetime(2026, 9, 6, tzinfo=UTC)),
            FailingRunner(),
        )
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        thread = await call(dispatcher, "thread.create")
        stdout = StringIO()

        await run_repl(
            ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
            thread.id,
            feedback=FeedbackPolicy.OFF,
            stdin=StringIO(),
            stdout=stdout,
            stderr=StringIO(),
        )

        assert ", failed\n  Last failure: feed unavailable\n" in stdout.getvalue()
        assert '  Routine "news" failed: feed unavailable\n' in stdout.getvalue()

    asyncio.run(scenario())


def test_repl_startup_explains_an_automatically_disabled_routine(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nenabled: true")
        runner = FailingRunner()
        dispatcher = runtime(
            instance,
            FakeClock(datetime(2026, 9, 6, tzinfo=UTC)),
            runner,
        )
        for _ in range(10):
            await call(dispatcher, "routine.run", name="news")
            await dispatcher.scheduler.drain()
        runner.result = TurnOutcome()
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        listed = await call(dispatcher, "routine.list")
        assert not listed.routines[0].enabled
        assert listed.routines[0].last_run.outcome == "work"
        thread = await call(dispatcher, "thread.create")
        stdout = StringIO()

        await run_repl(
            ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
            thread.id,
            feedback=FeedbackPolicy.OFF,
            stdin=StringIO(),
            stdout=stdout,
            stderr=StringIO(),
        )

        assert ", work\n" in stdout.getvalue()
        assert 'Routine "news" disabled after 10 failed firings: feed unavailable' in (
            stdout.getvalue()
        )
        assert (
            "Re-enable it by setting enabled = true in routines/news/ROUTINE.md."
            in stdout.getvalue()
        )

    asyncio.run(scenario())


def test_a_routine_parked_on_an_approval_lets_another_routine_run(tmp_path):
    from tests.test_repl import ApprovalReplRunner

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: Reflect", name="reflection")
        routine_file(instance, "description: Scan\nschedule: * * * * *", name="scan")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        runner = ApprovalReplRunner()
        dispatcher = runtime(instance, clock, runner)
        await dispatcher.scheduler.tick()
        await call(dispatcher, "routine.run", name="reflection")
        await runner.parked.wait()
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        async with asyncio.timeout(5):
            await dispatcher.scheduler.tick()
        routines = {item.name: item for item in (await call(dispatcher, "routine.list")).routines}
        assert routines["reflection"].last_run.outcome == "parked"
        assert routines["scan"].last_run is not None

    asyncio.run(scenario())


def test_parked_routine_holds_only_its_thread_and_interruption_is_neutral(tmp_path):
    from tests.test_repl import ApprovalReplRunner

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        clock = FakeClock(datetime(2026, 9, 6, tzinfo=UTC))
        dispatcher = runtime(instance, clock, FailingRunner())
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        runner = ApprovalReplRunner()
        dispatcher = runtime(instance, clock, runner)
        accepted = await call(dispatcher, "routine.run", name="news")
        await runner.parked.wait()
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.last_run.outcome == "parked" and routine.failure_count == 1
        restarted = runtime(instance, clock, runner)
        await restarted.scheduler.interrupt()
        routine = (await call(restarted, "routine.list")).routines[0]
        assert routine.last_run.outcome == "parked"
        user = await call(restarted, "thread.create")
        started = await call(restarted, "thread.turn.start", thread_id=user.id, message="Hello")
        assert isinstance(started, AcceptedResult)
        await call(restarted, "thread.turn.interrupt", thread_id=accepted.thread_id)
        await restarted.scheduler.drain()
        routine = (await call(restarted, "routine.list")).routines[0]
        assert routine.last_run.outcome == "interrupted" and routine.failure_count == 1
        assert len(routine.notices) == 1

    asyncio.run(scenario())


def test_daily_refusal_leaves_failure_count_unchanged(tmp_path):
    from kinby.core.budgets import DailyCost
    from kinby.instance import Budgets

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, FailingRunner())
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            turns=ScheduledTurnConfig(
                TurnConfig(
                    lambda _: fixed_turn_preparation(
                        budgets=Budgets(usd_per_day=1), daily_cost=DailyCost(usd=1)
                    ),
                    fixed_permission_ceiling,
                    ScriptedRunner(),
                ),
                SchedulerConfig(instance, clock),
            ),
        )
        assert dispatcher.scheduler is not None
        refused = await call(dispatcher, "routine.run", name="news")
        assert refused.code == "BUDGET_EXCEEDED"
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1
        accepted = await call(
            dispatcher,
            "routine.run",
            name="news",
            payload={"body": "pending", "content_type": "text/plain"},
        )
        assert isinstance(accepted, AcceptedResult)
        listed = await call(dispatcher, "routine.list")
        assert listed.routines[0].pending == 1
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 2
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.failure_count == 1 and len(routine.notices) == 1

    asyncio.run(scenario())


def test_many_frequent_routines_have_no_artificial_limit(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        for i in range(21):
            path = tmp_path / "routines" / f"routine-{i}" / "ROUTINE.md"
            path.parent.mkdir(parents=True)
            path.write_text("---\ndescription: Check\nschedule: * * * * *\n---\nCheck.")
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        listed = await call(dispatcher, "routine.list")
        assert len(listed.routines) == 21 and not listed.warnings
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        for _ in range(21):
            await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 21

    asyncio.run(scenario())


def test_reenable_with_failed_history_is_not_undone(tmp_path):
    async def scenario():
        from uuid import uuid4

        from kinby.contracts import ToolCall, ToolResult
        from kinby.plugins import ToolContext
        from kinby.plugins.instance_tools import instance_tools

        instance = instance_at(tmp_path)
        path = routine_file(
            instance, "description: News\nschedule: * * * * *\nenabled: true\ncatch_up: false"
        )
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, FailingRunner())
        for _ in range(10):
            await call(dispatcher, "routine.run", name="news")
            await dispatcher.scheduler.drain()
        set_enabled = next(
            tool for tool in instance_tools(instance) if tool.name == "routine_set_enabled"
        )
        thread_id = uuid4()
        turn_id = uuid4()
        arguments = {"name": "news", "enabled": True}
        log = EventLog(instance.manifest.state_dir)
        await log.append(
            thread_id,
            turn_id,
            ToolCall(
                call_id="enable-1",
                name="routine_set_enabled",
                arguments=arguments,
                write=True,
            ),
        )
        result = await set_enabled.ainvoke(
            arguments,
            ToolContext(instance=instance, thread_id=thread_id),
        )
        await log.append(
            thread_id,
            turn_id,
            ToolResult(
                call_id="enable-1",
                name="routine_set_enabled",
                output=result,
                error=False,
            ),
        )

        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.enabled and routine.failure_count == 1
        assert "enabled: true" in path.read_text()

    asyncio.run(scenario())


async def fail_routine(dispatcher, times):
    for _ in range(times):
        accepted = await call(dispatcher, "routine.run", name="news")
        await events_for(dispatcher, accepted.thread_id)
        await dispatcher.scheduler.drain()


@pytest.mark.parametrize("reenable", ["app", "file"])
def test_reenabling_an_automatically_disabled_routine_resets_its_failures(tmp_path, reenable):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nenabled: true")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), FailingRunner())
        await fail_routine(dispatcher, 10)
        if reenable == "app":
            await call(dispatcher, "routine.set_enabled", name="news", enabled=True)
        else:
            path.write_text(path.read_text().replace("enabled: false", "enabled: true"))

        assert (await call(dispatcher, "routine.list")).routines[0].failure_count == 0
        await fail_routine(dispatcher, 1)
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.enabled and routine.failure_count == 1
        assert [notice.kind for notice in routine.notices] == [
            "first-failure",
            "disabled",
            "first-failure",
        ]

    asyncio.run(scenario())


def test_a_run_right_after_a_reenable_counts_its_failure_as_the_first(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nenabled: true")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), FailingRunner())
        await fail_routine(dispatcher, 10)
        await call(dispatcher, "routine.set_enabled", name="news", enabled=True)

        await fail_routine(dispatcher, 1)
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.enabled and routine.failure_count == 1
        assert routine.notices[-1].kind == "first-failure"

    asyncio.run(scenario())


def test_a_restart_after_a_reenable_resets_the_failures_once(tmp_path):
    async def scenario():
        from kinby.contracts import RoutineFailuresReset

        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nenabled: true")
        clock = FakeClock(datetime(2026, 9, 6, tzinfo=UTC))
        await fail_routine(runtime(instance, clock, FailingRunner()), 10)
        path.write_text(path.read_text().replace("enabled: false", "enabled: true"))

        restarted = runtime(instance, clock)
        await restarted.scheduler.tick()
        await restarted.scheduler.tick()
        routine = (await call(restarted, "routine.list")).routines[0]
        assert routine.enabled and routine.failure_count == 0
        events = every_event(EventLog(instance.manifest.state_dir))
        assert sum(isinstance(event.payload, RoutineFailuresReset) for event in events) == 1

    asyncio.run(scenario())


def test_an_enable_tool_call_below_the_threshold_keeps_the_failure_streak(tmp_path):
    async def scenario():
        from uuid import uuid4

        from kinby.contracts import ToolCall, ToolResult

        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), FailingRunner())
        await fail_routine(dispatcher, 3)
        thread_id = uuid4()
        turn_id = uuid4()
        log = EventLog(instance.manifest.state_dir)
        await log.append(
            thread_id,
            turn_id,
            ToolCall(
                call_id="change-1",
                name="routine_set_enabled",
                arguments={"name": "news", "enabled": True},
                write=True,
            ),
        )
        await log.append(
            thread_id,
            turn_id,
            ToolResult(
                call_id="change-1", name="routine_set_enabled", output="enabled", error=False
            ),
        )

        assert (await call(dispatcher, "routine.list")).routines[0].failure_count == 3

    asyncio.run(scenario())


def test_final_text_head_excludes_text_before_a_tool_call(tmp_path):
    from kinby.contracts import ToolCall, ToolResult

    class ToolRunner(ScriptedRunner):
        async def run(self, turn, context):
            await context.emit(MessageDelta(text="I'll fetch the news."))
            await context.emit(ToolCall(call_id="fetch-1", name="fetch", arguments={}))
            await context.emit(
                ToolResult(call_id="fetch-1", name="fetch", output="News", error=False)
            )
            return await super().run(turn, context)

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), ToolRunner())
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.last_run.first_line == "News today"

    asyncio.run(scenario())


def test_worker_drain_returns_when_a_turn_parks(tmp_path):
    from tests.test_repl import ApprovalReplRunner

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nschedule: * * * * *")
        runner = ApprovalReplRunner()
        clock = FakeClock(datetime(2026, 9, 6, 9, tzinfo=UTC))
        dispatcher = runtime(instance, clock, runner)
        dispatcher.scheduler.start()
        await asyncio.sleep(0)
        clock.now = datetime(2026, 9, 6, 9, 1, tzinfo=UTC)
        dispatcher.scheduler.schedule()
        await runner.parked.wait()
        # Let the worker begin its next pass while the approval stays parked.
        dispatcher.scheduler.schedule()
        for _ in range(5):
            await asyncio.sleep(0)
        try:
            async with asyncio.timeout(0.2):
                await dispatcher.scheduler.drain()
        finally:
            await dispatcher.scheduler.stop()

    asyncio.run(scenario())


def test_duplicate_failure_is_counted_once_and_notices_reach_clients(tmp_path, capsys):
    from kinby.contracts import ErrorCode, TurnFailed
    from kinby.core.events import EventLog

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), FailingRunner())
        accepted = await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        await EventLog(instance.manifest.state_dir).append(
            accepted.thread_id,
            accepted.turn_id,
            TurnFailed(code=ErrorCode.INTERNAL, message="feed unavailable"),
        )
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.failure_count == 1 and len(routine.notices) == 1
        thread = await call(dispatcher, "thread.create")
        stdout = StringIO()
        await run_repl(
            ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)),
            thread.id,
            feedback=FeedbackPolicy.OFF,
            stdin=StringIO("/routines\n"),
            stdout=stdout,
            stderr=StringIO(),
        )
        assert 'Routine "news" failed: feed unavailable' in stdout.getvalue()

    asyncio.run(scenario())
    assert main(["routine", "list", "--instance", str(tmp_path)]) == 0
    assert 'Routine "news" failed: feed unavailable' in capsys.readouterr().out


def test_notice_watcher_announces_only_new_failures(tmp_path):
    from contextlib import suppress

    from kinby.cli.routines import watch_routine_notices

    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = FailingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        stdout = StringIO()
        watcher = asyncio.create_task(
            watch_routine_notices(
                ContractClient(dispatcher.dispatch, dispatcher.subscribe, set(Scope)), stdout
            )
        )
        try:
            await asyncio.sleep(0)
            assert stdout.getvalue() == ""
            runner.result = TurnOutcome()
            await call(dispatcher, "routine.run", name="news")
            await dispatcher.scheduler.drain()
            runner.result = CodeStepFailed("new failure")
            await call(dispatcher, "routine.run", name="news")
            await dispatcher.scheduler.drain()
            async with asyncio.timeout(3):
                while "new failure" not in stdout.getvalue():
                    await asyncio.sleep(0.01)
            assert "feed unavailable" not in stdout.getvalue()
            assert stdout.getvalue().count("new failure") == 1
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher

    asyncio.run(scenario())


@pytest.mark.parametrize("failures", [1, 10])
def test_success_after_restart_clears_unhandled_failure_actions(tmp_path, failures):
    async def scenario():
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nenabled: true")
        original = path.read_text()
        clock = FakeClock(datetime(2026, 9, 6, tzinfo=UTC))
        dispatcher = runtime(instance, clock, FailingRunner())
        for _ in range(failures):
            accepted = await call(dispatcher, "routine.run", name="news")
            await events_for(dispatcher, accepted.thread_id)
        dispatcher = runtime(instance, clock)
        accepted = await call(dispatcher, "routine.run", name="news")
        await events_for(dispatcher, accepted.thread_id)
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.failure_count == 0
        assert routine.notices == []
        assert routine.enabled and path.read_text() == original
        dispatcher = runtime(instance, clock)
        await dispatcher.scheduler.tick()
        assert (await call(dispatcher, "routine.list")).routines[0].notices == []
        assert path.read_text() == original

    asyncio.run(scenario())


def test_scheduler_keeps_the_last_valid_timezone_when_the_manifest_breaks(tmp_path):
    async def scenario():
        instance = instance_at(tmp_path)
        clock = FakeClock(datetime(2026, 9, 6, 8, tzinfo=UTC))
        dispatcher = runtime(instance, clock)
        (tmp_path / "kinby.toml").write_text("[unfinished")
        routine_file(instance, "description: News\nschedule: 0 9 * * *")
        listed = await call(dispatcher, "routine.list")
        assert not isinstance(listed, ErrorEnvelope)
        assert listed.routines[0].next_run == datetime(2026, 9, 6, 9, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        clock.now = datetime(2026, 9, 6, 9, tzinfo=UTC)
        await dispatcher.scheduler.tick()
        assert len((await call(dispatcher, "thread.list", filter="all")).threads) == 1

    asyncio.run(scenario())


def test_cli_lists_latest_failure_between_notices(tmp_path, capsys):
    async def scenario():
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        runner = FailingRunner()
        dispatcher = runtime(instance, FakeClock(datetime(2026, 9, 6, tzinfo=UTC)), runner)
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        runner.result = CodeStepFailed("most recent failure")
        await call(dispatcher, "routine.run", name="news")
        await dispatcher.scheduler.drain()
        routine = (await call(dispatcher, "routine.list")).routines[0]
        assert routine.last_failure == "most recent failure"
        assert len(routine.notices) == 1

    asyncio.run(scenario())
    assert main(["routine", "list", "--instance", str(tmp_path)]) == 0
    assert "Last failure: most recent failure" in capsys.readouterr().out
