import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from kinby.contracts import (
    ApprovalRequested,
    ErrorCode,
    ErrorEnvelope,
    Event,
    ModePinned,
    NotificationRaised,
    PermissionMode,
    ReminderCreateCommand,
    ReminderDelay,
    ReminderListResult,
    ReminderOrigin,
    ReminderStatus,
    ReminderSummary,
    ReminderTrigger,
    ReminderTurnOutcome,
    RoutineName,
    RoutineTrigger,
    Scope,
    TakeoverRequested,
    ThreadListResult,
    TurnCompleted,
    TurnStarted,
    UserOrigin,
)
from kinby.core.budgets import DailyCost
from kinby.core.dispatcher import ScheduledTurnConfig, TurnConfig, build_dispatcher
from kinby.core.errors import CodeStepFailed
from kinby.core.events import EventLog
from kinby.core.prompt import render_wake
from kinby.core.reminders import ReminderStore
from kinby.core.scheduler import Delivery, SchedulerConfig
from kinby.core.turn_metrics import UnpricedModel
from kinby.core.turns import ParkedTurn
from kinby.instance import Budgets, Instance, load_instance
from tests.helpers import every_event, fixed_permission_ceiling, fixed_turn_preparation
from tests.test_notify import recording_hub
from tests.test_routine_grants import CallingModel, answer, news_instance, next_stop
from tests.test_routines import instance_at, routine_file, signal_runtime
from tests.test_scheduler import FakeClock, ScriptedRunner, call, events_for, runtime

NOW = datetime(2026, 11, 28, 9, tzinfo=UTC)


def in_zone(path: Path, zone: str) -> Instance:
    instance_at(path)
    with (path / "kinby.toml").open("a") as manifest:
        manifest.write(f'[routines]\ntimezone = "{zone}"\n')
    return load_instance(path)


async def created(dispatcher, **payload) -> ReminderSummary:
    reminder = await call(dispatcher, "reminder.create", prompt="Check the deploy.", **payload)
    assert isinstance(reminder, ReminderSummary), reminder
    return reminder


async def refused(dispatcher, method, **payload) -> str:
    error = await call(dispatcher, method, **payload)
    assert isinstance(error, ErrorEnvelope), error
    assert error.code is ErrorCode.INVALID_ARGUMENT
    return error.message


async def listed(dispatcher, **payload) -> list[ReminderSummary]:
    result = await call(dispatcher, "reminder.list", **payload)
    assert isinstance(result, ReminderListResult), result
    return result.reminders


def reminder_turns(instance: Instance) -> list[TurnStarted]:
    return [
        event.payload
        for event in every_event(EventLog(instance.manifest.state_dir))
        if isinstance(event.payload, TurnStarted)
        and isinstance(event.payload.origin, ReminderOrigin)
    ]


@pytest.mark.parametrize(
    "delay,due",
    [
        ("30m", NOW + timedelta(minutes=30)),
        ("2h", NOW + timedelta(hours=2)),
        ("1h30m", NOW + timedelta(hours=1, minutes=30)),
        ("2d", NOW + timedelta(days=2)),
        ("45s", NOW + timedelta(seconds=45)),
    ],
)
def test_a_delay_comes_due_after_it_on_the_instance_clock(
    tmp_path: Path, delay: str, due: datetime
) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        reminder = await created(dispatcher, delay=delay, title="Deploy")

        assert reminder.due_at == due
        assert reminder.status is ReminderStatus.PENDING
        assert reminder.timezone == "UTC"
        assert reminder.title == "Deploy"
        assert reminder.created_at == NOW
        assert await listed(dispatcher) == [reminder]

    asyncio.run(scenario())


@pytest.mark.parametrize("delay", ["", "90", "0m", "1x", "m30", "-5m", "1h 30m"])
def test_a_delay_that_is_no_positive_duration_is_refused(tmp_path: Path, delay: str) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        await refused(dispatcher, "reminder.create", prompt="Check.", delay=delay)

        assert await listed(dispatcher) == []

    asyncio.run(scenario())


def test_an_at_with_an_offset_converts_to_utc(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))

        reminder = await created(dispatcher, at="2026-11-29T13:30:00-05:00")

        assert reminder.due_at == datetime(2026, 11, 29, 18, 30, tzinfo=UTC)
        assert reminder.timezone == "Europe/Madrid"

    asyncio.run(scenario())


def test_a_local_at_reads_in_the_instance_time_zone_or_the_one_given(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))

        in_madrid = await created(dispatcher, at="2026-11-29T13:30")
        in_new_york = await created(dispatcher, at="2026-11-29T13:30", timezone="America/New_York")

        assert in_madrid.due_at == datetime(2026, 11, 29, 12, 30, tzinfo=UTC)
        assert in_madrid.local_due_at.isoformat() == "2026-11-29T13:30:00+01:00"
        assert in_new_york.due_at == datetime(2026, 11, 29, 18, 30, tzinfo=UTC)
        assert in_new_york.timezone == "America/New_York"
        assert in_new_york.local_due_at.isoformat() == "2026-11-29T13:30:00-05:00"

    asyncio.run(scenario())


def test_an_unknown_time_zone_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        message = await refused(
            dispatcher,
            "reminder.create",
            prompt="Check.",
            at="2026-11-29T13:30",
            timezone="Mars/Olympus",
        )

        assert "Mars/Olympus" in message

    asyncio.run(scenario())


def test_a_local_time_the_clocks_skip_is_refused_naming_the_gap(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))

        message = await refused(
            dispatcher, "reminder.create", prompt="Check.", at="2027-03-28T02:30"
        )

        assert "2027-03-28 02:30" in message
        assert "from 02:00 to 03:00" in message
        assert "01:59" in message
        assert "03:00" in message
        assert await listed(dispatcher) == []

    asyncio.run(scenario())


def test_a_local_time_the_clocks_repeat_takes_its_first_occurrence(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))

        reminder = await created(dispatcher, at="2027-10-31T02:30")

        assert reminder.due_at == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)
        assert reminder.local_due_at.isoformat() == "2027-10-31T02:30:00+02:00"

    asyncio.run(scenario())


@pytest.mark.parametrize("at", ["2026-11-28T10:00", "2026-11-28T09:59", "2026-11-28T08:00:00Z"])
def test_a_time_not_after_the_clock_is_refused_with_the_local_time(tmp_path: Path, at: str) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))

        message = await refused(dispatcher, "reminder.create", prompt="Check.", at=at)

        assert "2026-11-28 10:00 CET" in message

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "times", [{}, {"delay": "5m", "at": "2026-11-29T13:30"}], ids=["neither", "both"]
)
def test_a_reminder_takes_one_of_delay_or_at(tmp_path: Path, times: dict[str, str]) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        await refused(dispatcher, "reminder.create", prompt="Check.", **times)

    asyncio.run(scenario())


def test_a_pending_reminder_is_rescheduled_or_edited_alone(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), clock)
        reminder = await created(dispatcher, delay="1h")
        clock.now = NOW + timedelta(minutes=10)

        moved = await call(dispatcher, "reminder.update", id=reminder.id, delay="2h")
        edited = await call(
            dispatcher, "reminder.update", id=reminder.id, prompt="Ask Ana.", title="Ana"
        )
        zoned = await call(
            dispatcher,
            "reminder.update",
            id=reminder.id,
            at="2026-11-29T13:30",
            timezone="America/New_York",
        )

        assert isinstance(moved, ReminderSummary)
        assert moved.due_at == NOW + timedelta(hours=2, minutes=10)
        assert moved.prompt == "Check the deploy."
        assert isinstance(edited, ReminderSummary)
        assert edited.due_at == moved.due_at
        assert (edited.prompt, edited.title) == ("Ask Ana.", "Ana")
        assert isinstance(zoned, ReminderSummary)
        assert zoned.due_at == datetime(2026, 11, 29, 18, 30, tzinfo=UTC)
        assert zoned.timezone == "America/New_York"
        assert await listed(dispatcher) == [zoned]

    asyncio.run(scenario())


def test_an_update_refuses_both_times_or_a_time_zone_alone(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))
        reminder = await created(dispatcher, delay="1h")

        await refused(
            dispatcher, "reminder.update", id=reminder.id, delay="2h", at="2026-11-29T13:30"
        )
        await refused(dispatcher, "reminder.update", id=reminder.id, timezone="Europe/Madrid")

    asyncio.run(scenario())


def test_a_cancelled_reminder_never_fires_and_is_closed_to_changes(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        reminder = await created(dispatcher, delay="5m")

        cancelled = await call(dispatcher, "reminder.cancel", id=reminder.id)
        clock.now = NOW + timedelta(hours=1)
        await dispatcher.scheduler.tick()

        assert isinstance(cancelled, ReminderSummary)
        assert cancelled.status is ReminderStatus.CANCELLED
        assert reminder_turns(instance) == []
        assert await listed(dispatcher) == []
        assert await listed(dispatcher, closed=True) == [cancelled]
        assert "cancelled" in await refused(dispatcher, "reminder.cancel", id=reminder.id)
        assert "cancelled" in await refused(
            dispatcher, "reminder.update", id=reminder.id, prompt="Again."
        )

    asyncio.run(scenario())


def test_a_reminder_not_found_is_named(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))
        missing = uuid4()

        error = await call(dispatcher, "reminder.cancel", id=missing)

        assert isinstance(error, ErrorEnvelope)
        assert error.code is ErrorCode.NOT_FOUND
        assert str(missing) in error.message

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "method,payload,scope",
    [
        ("reminder.list", {}, Scope.INSTANCE_READ),
        ("reminder.create", {"prompt": "Check.", "delay": "5m"}, Scope.INSTANCE_ADMIN),
        ("reminder.update", {"id": str(uuid4()), "prompt": "Check."}, Scope.INSTANCE_ADMIN),
        ("reminder.cancel", {"id": str(uuid4())}, Scope.INSTANCE_ADMIN),
    ],
)
def test_reminder_methods_need_their_scope(
    tmp_path: Path, method: str, payload: dict[str, str], scope: Scope
) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        denied = await dispatcher.dispatch(method, payload, set(Scope) - {scope})

        assert isinstance(denied, ErrorEnvelope)
        assert denied.code is ErrorCode.PERMISSION_DENIED

    asyncio.run(scenario())


def test_a_due_reminder_fires_once_in_a_fresh_thread_the_sidebar_shows(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        reminder = await created(dispatcher, delay="30m", title="Deploy")

        clock.now = NOW + timedelta(minutes=29)
        await dispatcher.scheduler.tick()
        assert reminder_turns(instance) == []

        clock.now = NOW + timedelta(minutes=30)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        [started] = reminder_turns(instance)
        assert started.message == "Check the deploy."
        assert started.origin == ReminderOrigin(
            reminder_id=reminder.id,
            scheduled_for=reminder.due_at,
            trigger=ReminderTrigger.SCHEDULED,
        )
        [fired] = await listed(dispatcher, closed=True)
        assert fired.status is ReminderStatus.FIRED
        assert fired.fired_at == clock.now
        assert fired.outcome is ReminderTurnOutcome.COMPLETED
        assert fired.completed_at == clock.now
        sidebar = await call(dispatcher, "thread.list", filter="sidebar")
        assert isinstance(sidebar, ThreadListResult)
        assert [(thread.id, thread.title) for thread in sidebar.threads] == [
            (fired.fired_thread_id, "Deploy")
        ]
        assert fired.fired_turn_id is not None
        closing = EventLog(instance.manifest.state_dir).turn_events(fired.fired_turn_id)[-1]
        assert isinstance(closing.payload, TurnCompleted)

    asyncio.run(scenario())


def test_an_archived_reminder_thread_leaves_the_sidebar(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        dispatcher = runtime(instance_at(tmp_path), clock)
        await created(dispatcher, delay="1m")
        clock.now = NOW + timedelta(minutes=1)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        [fired] = await listed(dispatcher, closed=True)

        await call(dispatcher, "thread.archive", thread_id=fired.fired_thread_id)

        sidebar = await call(dispatcher, "thread.list", filter="sidebar")
        assert isinstance(sidebar, ThreadListResult)
        assert sidebar.threads == []

    asyncio.run(scenario())


def test_a_reminder_fires_into_its_thread_in_that_threads_mode(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        thread = await call(dispatcher, "thread.create", title="Deploys")
        await call(dispatcher, "thread.mode.set", thread_id=thread.id, mode="read-only")
        store = ReminderStore(instance.manifest.state_dir, EventLog(instance.manifest.state_dir))
        store.create(
            ReminderCreateCommand(
                prompt="Check the deploy.", delay=ReminderDelay("5m"), thread_id=thread.id
            ),
            zone=instance.manifest.routines.timezone,
            now=NOW,
        )

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        [started] = reminder_turns(instance)
        assert started.permission_mode == "read-only"
        [fired] = await listed(dispatcher, closed=True)
        assert fired.fired_thread_id == thread.id
        threads = await call(dispatcher, "thread.list", filter="all")
        assert [listed_thread.id for listed_thread in threads.threads] == [thread.id]

    asyncio.run(scenario())


def test_an_overdue_reminder_catches_up_once_after_a_restart(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        reminder = await created(runtime(instance, clock), delay="10m")

        clock.now = NOW + timedelta(hours=3)
        restarted = runtime(instance, clock)
        await restarted.scheduler.tick()
        await restarted.scheduler.tick()
        await restarted.scheduler.drain()
        again = runtime(instance, clock)
        await again.scheduler.tick()
        await again.scheduler.drain()

        [started] = reminder_turns(instance)
        assert started.origin == ReminderOrigin(
            reminder_id=reminder.id,
            scheduled_for=NOW + timedelta(minutes=10),
            trigger=ReminderTrigger.CATCH_UP,
        )
        [fired] = await listed(again, closed=True)
        assert fired.outcome is ReminderTurnOutcome.COMPLETED

    asyncio.run(scenario())


def test_due_reminders_fire_oldest_first_one_per_pass(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        later = await created(dispatcher, delay="20m", title="Later")
        sooner = await created(dispatcher, delay="10m", title="Sooner")

        clock.now = NOW + timedelta(hours=1)
        await dispatcher.scheduler.tick()
        first = [
            started.origin.reminder_id
            for started in reminder_turns(instance)
            if isinstance(started.origin, ReminderOrigin)
        ]
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert first == [sooner.id]
        assert [
            started.origin.reminder_id
            for started in reminder_turns(instance)
            if isinstance(started.origin, ReminderOrigin)
        ] == [
            sooner.id,
            later.id,
        ]

    asyncio.run(scenario())


def test_a_reminder_the_contract_creates_wakes_the_scheduler(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        dispatcher.scheduler.start()
        await asyncio.sleep(0)

        await created(dispatcher, delay="1m")
        clock.now = NOW + timedelta(minutes=1)
        async with asyncio.timeout(3):
            while not reminder_turns(instance):
                await asyncio.sleep(0)
        await dispatcher.scheduler.stop()
        await dispatcher.scheduler.drain()

        [fired] = await listed(dispatcher, closed=True)
        assert fired.status is ReminderStatus.FIRED

    asyncio.run(scenario())


@pytest.mark.parametrize("trigger", list(ReminderTrigger))
def test_a_reminder_wakes_with_its_due_time_and_says_when_it_fires_late(
    trigger: ReminderTrigger,
) -> None:
    origin = ReminderOrigin(reminder_id=uuid4(), scheduled_for=NOW, trigger=trigger)

    wake = render_wake(origin, "Check the deploy.")

    assert "2026-11-28 09:00 UTC" in wake
    assert "notify" in wake
    assert wake.endswith("\n\nCheck the deploy.")
    assert ("late" in wake) is (trigger is ReminderTrigger.CATCH_UP)


def in_thread(instance: Instance, thread_id: UUID, delay: str = "5m") -> ReminderSummary:
    """A reminder made in a turn of the thread, which wakes back into it."""
    store = ReminderStore(instance.manifest.state_dir, EventLog(instance.manifest.state_dir))
    return store.create(
        ReminderCreateCommand(
            prompt="Check the deploy.", delay=ReminderDelay(delay), thread_id=thread_id
        ),
        zone=instance.manifest.routines.timezone,
        now=NOW,
    )


class UserTurnHoldingRunner(ScriptedRunner):
    """Holds each user turn until released, and runs the rest through."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def run(self, turn, context):
        if isinstance(turn.origin, UserOrigin):
            await self.release.wait()
        return await super().run(turn, context)


class UserTurnParkingRunner(ScriptedRunner):
    """Parks each user turn on *park*, and runs the rest through."""

    def __init__(self, park: ApprovalRequested | TakeoverRequested) -> None:
        self.park = park
        self.parked = asyncio.Event()

    async def run(self, turn, context):
        if not isinstance(turn.origin, UserOrigin):
            return await super().run(turn, context)
        await context.emit(self.park)
        self.parked.set()
        return ParkedTurn()


def test_a_reminder_waits_out_a_live_turn_in_its_thread(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        runner = UserTurnHoldingRunner()
        dispatcher = runtime(instance, clock, runner)
        thread = await call(dispatcher, "thread.create", title="Deploys")
        await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")
        reminder = in_thread(instance, thread.id)

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        waiting = (await listed(dispatcher))[0].status
        runner.release.set()
        await events_for(dispatcher, thread.id)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert waiting is ReminderStatus.PENDING
        [started] = reminder_turns(instance)
        assert isinstance(started.origin, ReminderOrigin)
        assert started.origin.reminder_id == reminder.id
        [fired] = await listed(dispatcher, closed=True)
        assert fired.fired_thread_id == thread.id
        threads = await call(dispatcher, "thread.list", filter="all")
        assert [listed_thread.id for listed_thread in threads.threads] == [thread.id]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "park",
    [
        ApprovalRequested(
            approval_id=uuid4(), name="write_note", arguments={}, rule="mode.ask.write"
        ),
        TakeoverRequested(takeover_id=uuid4(), reason="Sign in."),
    ],
    ids=["approval", "takeover"],
)
def test_a_reminder_waits_out_a_parked_turn_in_its_thread(
    tmp_path: Path, park: ApprovalRequested | TakeoverRequested
) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        runner = UserTurnParkingRunner(park)
        dispatcher = runtime(instance, clock, runner)
        thread = await call(dispatcher, "thread.create", title="Deploys")
        await call(dispatcher, "thread.turn.start", thread_id=thread.id, message="Hi")
        await runner.parked.wait()
        await dispatcher.scheduler.drain()
        in_thread(instance, thread.id)

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        waiting = (await listed(dispatcher))[0].status
        await call(dispatcher, "thread.turn.interrupt", thread_id=thread.id)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert waiting is ReminderStatus.PENDING
        assert len(reminder_turns(instance)) == 1
        [fired] = await listed(dispatcher, closed=True)
        assert fired.fired_thread_id == thread.id
        assert fired.outcome is ReminderTurnOutcome.COMPLETED

    asyncio.run(scenario())


def test_a_reminder_unarchives_the_thread_it_fires_into(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock)
        thread = await call(dispatcher, "thread.create", title="Deploys")
        await call(dispatcher, "thread.archive", thread_id=thread.id)
        in_thread(instance, thread.id)

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        sidebar = await call(dispatcher, "thread.list", filter="sidebar")
        assert isinstance(sidebar, ThreadListResult)
        assert [
            (listed_thread.id, listed_thread.archived) for listed_thread in sidebar.threads
        ] == [(thread.id, False)]

    asyncio.run(scenario())


def refusing_runtime(instance: Instance, clock: FakeClock, refusal: str):
    preparation = (
        partial(fixed_turn_preparation, budgets=Budgets(usd_per_day=1), daily_cost=DailyCost(usd=2))
        if refusal == "budget"
        else partial(
            fixed_turn_preparation,
            budgets=Budgets(usd_per_day=1),
            unpriced_model=UnpricedModel("custom:unpriced"),
        )
    )
    return build_dispatcher(
        instance.manifest.state_dir,
        event_log=EventLog(instance.manifest.state_dir, clock=clock),
        turns=ScheduledTurnConfig(
            TurnConfig(preparation, fixed_permission_ceiling, ScriptedRunner()),
            SchedulerConfig(instance, clock),
        ),
    )


@pytest.mark.parametrize("refusal,reason", [("budget", "budget"), ("unpriced", "no price")])
def test_a_refused_reminder_fails_at_once_and_notifies_in_a_fresh_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str, reason: str
) -> None:
    async def scenario() -> None:
        async with recording_hub(monkeypatch) as hub:
            clock = FakeClock(NOW)
            instance = instance_at(tmp_path)
            dispatcher = refusing_runtime(instance, clock, refusal)
            await created(dispatcher, delay="5m", title="Deploy")

            clock.now = NOW + timedelta(minutes=5)
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.tick()
            clock.now = NOW + timedelta(days=1)
            await dispatcher.scheduler.tick()
            await refusing_runtime(instance, clock, refusal).scheduler.tick()

            [failed] = await listed(dispatcher, closed=True)
            assert failed.status is ReminderStatus.FAILED
            assert failed.failure_reason is not None
            assert reason in failed.failure_reason
            assert reminder_turns(instance) == []
            threads = await call(dispatcher, "thread.list", filter="all")
            [thread] = threads.threads
            assert thread.title == "Deploy"
            [raised] = hub.raised
            assert raised.thread_id == thread.id
            assert raised.source == "Deploy"
            assert reason in raised.text

    asyncio.run(scenario())


def test_a_refused_reminder_notifies_in_its_own_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with recording_hub(monkeypatch) as hub:
            clock = FakeClock(NOW)
            instance = instance_at(tmp_path)
            dispatcher = refusing_runtime(instance, clock, "budget")
            thread = await call(dispatcher, "thread.create", title="Deploys")
            in_thread(instance, thread.id)

            clock.now = NOW + timedelta(minutes=5)
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.tick()

            [raised] = hub.raised
            assert raised.thread_id == thread.id
            assert raised.source == "Deploys"
            threads = await call(dispatcher, "thread.list", filter="all")
            assert [listed_thread.id for listed_thread in threads.threads] == [thread.id]

    asyncio.run(scenario())


class FailingRunner(ScriptedRunner):
    async def run(self, turn, context):
        raise CodeStepFailed("deploy API unavailable")


def test_a_failed_reminder_turn_notifies_once_and_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with recording_hub(monkeypatch) as hub:
            clock = FakeClock(NOW)
            instance = instance_at(tmp_path)
            dispatcher = runtime(instance, clock, FailingRunner())
            await created(dispatcher, delay="5m", title="Deploy")

            clock.now = NOW + timedelta(minutes=5)
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.drain()
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.tick()
            restarted = runtime(instance, clock, FailingRunner())
            clock.now = NOW + timedelta(days=1)
            await restarted.scheduler.tick()
            await restarted.scheduler.drain()

            assert len(reminder_turns(instance)) == 1
            [fired] = await listed(restarted, closed=True)
            assert fired.status is ReminderStatus.FIRED
            assert fired.outcome is ReminderTurnOutcome.FAILED
            [raised] = hub.raised
            assert raised.thread_id == fired.fired_thread_id
            assert raised.source == "Deploy"
            assert "deploy API unavailable" in raised.text

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "times,named",
    [
        ({"delay": "999999999d"}, "999999999d"),
        ({"delay": "9999999999d"}, "9999999999d"),
        ({"at": "9999-12-31T23:59", "timezone": "America/New_York"}, "9999-12-31T23:59"),
        ({"at": "0001-01-01T00:00", "timezone": "Asia/Tokyo"}, "0001-01-01T00:00"),
        ({"at": "9999-12-31T23:30:00Z", "timezone": "Asia/Tokyo"}, "9999-12-31T23:30:00+00:00"),
        ({"delay": "2912111d14h30m", "timezone": "Europe/Madrid"}, "2912111d14h30m"),
        pytest.param({"delay": f"{'1' * 5000}s"}, f"{'1' * 5000}s", id="past-int-digits"),
    ],
)
def test_a_time_out_of_range_is_refused_naming_it(
    tmp_path: Path, times: dict[str, str], named: str
) -> None:
    async def scenario() -> None:
        dispatcher = runtime(instance_at(tmp_path), FakeClock(NOW))

        message = await refused(dispatcher, "reminder.create", prompt="Check.", **times)

        assert named in message
        assert await listed(dispatcher) == []

    asyncio.run(scenario())


def test_an_update_reads_a_local_at_in_the_instance_time_zone(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))
        reminder = await created(dispatcher, at="2026-11-29T09:00", timezone="America/New_York")

        moved = await call(dispatcher, "reminder.update", id=reminder.id, at="2026-11-29T13:30")

        assert isinstance(moved, ReminderSummary)
        assert moved.due_at == datetime(2026, 11, 29, 12, 30, tzinfo=UTC)
        assert moved.timezone == "Europe/Madrid"

    asyncio.run(scenario())


def test_a_reminder_waits_while_its_thread_compacts(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        compacted = asyncio.Event()
        release = asyncio.Event()

        async def compact(thread_id: UUID, focus: str | None) -> Event:
            compacted.set()
            await release.wait()
            return Event(
                sequence=1,
                thread_id=thread_id,
                turn_id=uuid4(),
                payload=ModePinned(mode=PermissionMode.ASK),
                timestamp=clock.now,
            )

        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            event_log=EventLog(instance.manifest.state_dir, clock=clock),
            turns=ScheduledTurnConfig(
                TurnConfig(
                    fixed_turn_preparation,
                    fixed_permission_ceiling,
                    ScriptedRunner(),
                    compact=compact,
                ),
                SchedulerConfig(instance, clock),
            ),
        )
        thread = await call(dispatcher, "thread.create", title="Deploys")
        store = ReminderStore(instance.manifest.state_dir, EventLog(instance.manifest.state_dir))
        held = store.create(
            ReminderCreateCommand(
                prompt="Check the deploy.", delay=ReminderDelay("5m"), thread_id=thread.id
            ),
            zone=instance.manifest.routines.timezone,
            now=NOW,
        )
        fresh = await created(dispatcher, delay="6m")
        compacting = asyncio.create_task(call(dispatcher, "thread.compact", thread_id=thread.id))
        await compacted.wait()

        clock.now = NOW + timedelta(minutes=10)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        ids_while_compacting = [
            started.origin.reminder_id
            for started in reminder_turns(instance)
            if isinstance(started.origin, ReminderOrigin)
        ]
        release.set()
        await compacting
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        assert ids_while_compacting == [fresh.id]
        [fired] = [
            reminder for reminder in await listed(dispatcher, closed=True) if reminder.id == held.id
        ]
        assert fired.status is ReminderStatus.FIRED
        assert fired.fired_thread_id == thread.id

    asyncio.run(scenario())


def test_a_reminder_turn_parked_on_an_approval_resumes_once_answered(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = news_instance(tmp_path)
        dispatcher, _ = signal_runtime(instance, CallingModel("post"), clock=clock)
        await created(dispatcher, delay="1m")

        clock.now = NOW + timedelta(minutes=1)
        await dispatcher.scheduler.tick()
        [fired] = await listed(dispatcher, closed=True)
        assert fired.fired_thread_id is not None
        parked = await next_stop(dispatcher, fired.fired_thread_id)
        answered = await answer(dispatcher, parked, "approve")
        assert not isinstance(answered, ErrorEnvelope), answered
        closed = await next_stop(dispatcher, fired.fired_thread_id, parked.sequence)

        assert isinstance(closed.payload, TurnCompleted), closed.payload

    asyncio.run(scenario())


def test_an_update_to_a_time_its_zone_cannot_show_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        dispatcher = runtime(in_zone(tmp_path, "Europe/Madrid"), FakeClock(NOW))
        reminder = await created(dispatcher, delay="1h")

        message = await refused(
            dispatcher, "reminder.update", id=reminder.id, at="9999-12-31T23:30:00Z"
        )

        assert "9999-12-31T23:30:00+00:00" in message
        assert await listed(dispatcher) == [reminder]

    asyncio.run(scenario())


def notifications(instance: Instance) -> list[NotificationRaised]:
    return [
        event.payload
        for event in every_event(EventLog(instance.manifest.state_dir))
        if isinstance(event.payload, NotificationRaised)
    ]


def test_a_refused_reminder_without_a_hub_route_fails_with_no_notification(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = refusing_runtime(instance, clock, "budget")
        await created(dispatcher, delay="5m", title="Deploy")

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.tick()

        [failed] = await listed(dispatcher, closed=True)
        assert failed.status is ReminderStatus.FAILED
        threads = await call(dispatcher, "thread.list", filter="all")
        assert threads.threads == []
        assert notifications(instance) == []

    asyncio.run(scenario())


def test_a_failed_reminder_turn_without_a_hub_route_records_no_notification(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        dispatcher = runtime(instance, clock, FailingRunner())
        await created(dispatcher, delay="5m")

        clock.now = NOW + timedelta(minutes=5)
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        await dispatcher.scheduler.tick()

        [fired] = await listed(dispatcher, closed=True)
        assert fired.outcome is ReminderTurnOutcome.FAILED
        assert notifications(instance) == []

    asyncio.run(scenario())


def test_a_reminder_behind_a_delivery_the_budget_refuses_is_refused_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with recording_hub(monkeypatch) as hub:
            clock = FakeClock(NOW)
            instance = instance_at(tmp_path)
            routine_file(instance, "description: Issues", name="issues")
            dispatcher = refusing_runtime(instance, clock, "budget")
            await dispatcher.scheduler.receive(
                RoutineName("issues"),
                Delivery(headers={}, content_type="text/plain", body="opened", received_at=NOW),
                RoutineTrigger.SIGNAL,
            )
            await created(dispatcher, delay="5m", title="Deploy")

            clock.now = NOW + timedelta(minutes=5)
            await dispatcher.scheduler.tick()
            await dispatcher.scheduler.tick()

            [failed] = await listed(dispatcher, closed=True)
            assert failed.status is ReminderStatus.FAILED
            assert [raised.source for raised in hub.raised] == ["Deploy"]

    asyncio.run(scenario())


def test_a_reminder_behind_a_routine_the_budget_refuses_is_refused_in_the_same_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with recording_hub(monkeypatch) as hub:
            clock = FakeClock(NOW)
            instance = instance_at(tmp_path)
            routine_file(instance, "description: News\nschedule: 3 9 * * *")
            dispatcher = refusing_runtime(instance, clock, "budget")
            await created(dispatcher, delay="5m", title="Deploy")
            await dispatcher.scheduler.tick()

            clock.now = NOW + timedelta(minutes=5)
            await dispatcher.scheduler.tick()

            [failed] = await listed(dispatcher, closed=True)
            assert failed.status is ReminderStatus.FAILED
            # The hub takes what the pass recorded at the start of the next one.
            await dispatcher.scheduler.tick()
            assert "Deploy" in [raised.source for raised in hub.raised]
            routines = await call(dispatcher, "routine.list")
            assert routines.routines[0].next_run == NOW + timedelta(days=1, minutes=3)
            assert reminder_turns(instance) == []

    asyncio.run(scenario())
