"""A turn keeps reminders with the reminder tools, on the instance clock the scheduler fires them
by. A turn the user starts runs them unasked; any other wake asks as for any write (ADR 0136)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from langchain_core.messages import AIMessageChunk

from kinby.contracts import (
    AcceptedResult,
    ApprovalRequested,
    Event,
    PermissionMode,
    ReminderCreateCommand,
    ReminderDelay,
    ReminderStatus,
    ThreadCreateResult,
    ToolGated,
    ToolResult,
)
from kinby.core.dispatcher import (
    Dispatcher,
    ScheduledDispatcher,
    ScheduledTurnConfig,
    TurnConfig,
    build_dispatcher,
)
from kinby.core.events import EventLog
from kinby.core.gate import asks_every_call
from kinby.core.reminders import ReminderStore
from kinby.core.scheduler import SchedulerConfig
from kinby.core.turn_runner import ChatModel, LangGraphRunner
from kinby.instance import Instance
from kinby.instance.permissions import SHIPPED_POLICY
from kinby.plugins.reminders import reminder_tools
from tests.helpers import every_event
from tests.test_gate import ScriptedModel
from tests.test_reminders import in_zone, listed, reminder_turns
from tests.test_routine_grants import next_stop, turn_events
from tests.test_routines import instance_at, routine_file
from tests.test_scheduler import FakeClock, call

#: 10:00 in Madrid.
NOW = datetime(2026, 11, 28, 9, tzinfo=UTC)


def runtime(instance: Instance, model: ChatModel, clock: FakeClock) -> ScheduledDispatcher:
    """Model turns of *model* and the scheduler, on one *clock*."""
    log = EventLog(instance.manifest.state_dir, clock=clock)
    runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model, clock=clock)
    return build_dispatcher(
        instance.manifest.state_dir,
        event_log=log,
        clock=clock,
        turns=ScheduledTurnConfig(
            TurnConfig(runner.prepare_for_turn, runner.permission_ceiling, runner),
            SchedulerConfig(instance, clock),
        ),
    )


def using(name: str, **arguments: object) -> AIMessageChunk:
    return AIMessageChunk(
        content="",
        tool_calls=[{"name": name, "args": arguments, "id": f"{name}-call", "type": "tool_call"}],
    )


def done() -> AIMessageChunk:
    return AIMessageChunk(content="Done")


def permissions(instance: Instance, text: str) -> None:
    (instance.path / "permissions.toml").write_text(text, encoding="utf-8")


async def user_turn(dispatcher: Dispatcher) -> tuple[UUID, list[Event]]:
    """Start a turn in a new thread, and return the thread and its events once the turn stops."""
    created = await call(dispatcher, "thread.create")
    assert isinstance(created, ThreadCreateResult)
    accepted = await call(dispatcher, "thread.turn.start", thread_id=created.id, message="Hi")
    assert isinstance(accepted, AcceptedResult), accepted
    stop = await next_stop(dispatcher, created.id)
    if isinstance(stop.payload, ApprovalRequested):
        return created.id, [stop]
    return created.id, await turn_events(dispatcher, created.id)


def result_of(events: list[Event], name: str) -> ToolResult:
    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == name
    ]
    return result


def gate_of(events: list[Event], name: str) -> tuple[str, str]:
    [gated] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolGated) and event.payload.name == name
    ]
    return gated.action.value, gated.rule


def stored(instance: Instance, delay: str = "1h") -> UUID:
    """A reminder an earlier turn made, due *delay* after NOW."""
    store = ReminderStore(instance.manifest.state_dir, EventLog(instance.manifest.state_dir))
    return store.create(
        ReminderCreateCommand(prompt="Check the deploy.", delay=ReminderDelay(delay)),
        zone=instance.manifest.routines.timezone,
        now=NOW,
    ).id


async def fire(dispatcher: ScheduledDispatcher, clock: FakeClock, after: timedelta) -> None:
    clock.now = NOW + after
    await dispatcher.scheduler.tick()
    await dispatcher.scheduler.drain()


def test_a_reminder_wakes_in_the_thread_that_made_it_and_echoes_its_instant(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = in_zone(tmp_path, "Europe/Madrid")
        model = ScriptedModel(
            [using("reminder_create", prompt="Check the deploy.", delay="2h"), done(), done()]
        )
        dispatcher = runtime(instance, model, clock)

        thread_id, events = await user_turn(dispatcher)
        created = json.loads(result_of(events, "reminder_create").output)
        await fire(dispatcher, clock, timedelta(hours=2))

        assert datetime.fromisoformat(created["due_at"]) == NOW + timedelta(hours=2)
        assert created["local_due_at"] == "2026-11-28T12:00:00+01:00"
        assert created["thread_id"] == str(thread_id)
        [fired] = await listed(dispatcher, closed=True)
        assert fired.status is ReminderStatus.FIRED
        assert fired.fired_thread_id == thread_id

    asyncio.run(scenario())


def test_a_reminder_for_a_new_thread_wakes_in_a_fresh_one(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        model = ScriptedModel(
            [
                using("reminder_create", prompt="Book the flight.", delay="30m", new_thread=True),
                done(),
                done(),
            ]
        )
        dispatcher = runtime(instance, model, clock)

        thread_id, _ = await user_turn(dispatcher)
        [pending] = await listed(dispatcher)
        await fire(dispatcher, clock, timedelta(minutes=30))

        assert pending.thread_id is None
        [fired] = await listed(dispatcher, closed=True)
        assert fired.fired_thread_id not in (None, thread_id)
        assert len(reminder_turns(instance)) == 1

    asyncio.run(scenario())


def test_reminder_list_tells_the_local_time_and_time_zone(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = in_zone(tmp_path, "Europe/Madrid")
        reminder_id = stored(instance)
        model = ScriptedModel([using("reminder_list"), done()])
        dispatcher = runtime(instance, model, FakeClock(NOW))

        _, events = await user_turn(dispatcher)
        listing = json.loads(result_of(events, "reminder_list").output)

        assert listing["now"] == "2026-11-28T10:00:00+01:00"
        assert listing["timezone"] == "Europe/Madrid"
        assert [reminder["id"] for reminder in listing["reminders"]] == [str(reminder_id)]

    asyncio.run(scenario())


def test_a_users_turn_reschedules_and_cancels_reminders_unasked(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        permissions(instance, 'mode = "ask"\n')
        moved, dropped = stored(instance), stored(instance)
        model = ScriptedModel(
            [
                using("reminder_update", id=str(moved), delay="3h", title="Deploy"),
                using("reminder_cancel", id=str(dropped)),
                done(),
            ]
        )
        dispatcher = runtime(instance, model, FakeClock(NOW))

        _, events = await user_turn(dispatcher)

        assert gate_of(events, "reminder_update") == ("allow", "reminder")
        assert gate_of(events, "reminder_cancel") == ("allow", "reminder")
        reminders = {reminder.id: reminder for reminder in await listed(dispatcher, closed=True)}
        assert (reminders[moved].due_at, reminders[moved].title) == (
            NOW + timedelta(hours=3),
            "Deploy",
        )
        assert reminders[dropped].status is ReminderStatus.CANCELLED

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("at", "refusal"),
    [
        ("2027-03-28T02:30", "does not exist in Europe/Madrid"),
        ("2026-11-28T09:30", "the current time, 2026-11-28 10:00 CET"),
    ],
)
def test_a_time_the_reminder_cannot_come_due_at_is_the_tools_error(
    tmp_path: Path, at: str, refusal: str
) -> None:
    async def scenario() -> None:
        instance = in_zone(tmp_path, "Europe/Madrid")
        model = ScriptedModel([using("reminder_create", prompt="Check.", at=at), done()])
        dispatcher = runtime(instance, model, FakeClock(NOW))

        _, events = await user_turn(dispatcher)
        result = result_of(events, "reminder_create")

        assert result.error
        assert refusal in result.output
        assert await listed(dispatcher) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "action"),
    [("full-access", "allow"), ("auto", "allow"), ("ask", "allow"), ("read-only", "deny")],
)
def test_a_users_turn_creates_a_reminder_unasked_in_every_mode_but_read_only(
    tmp_path: Path, mode: str, action: str
) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        permissions(instance, f'mode = "{mode}"\n')
        model = ScriptedModel([using("reminder_create", prompt="Check.", delay="1h"), done()])
        dispatcher = runtime(instance, model, FakeClock(NOW))

        _, events = await user_turn(dispatcher)

        assert gate_of(events, "reminder_create") == (action, "reminder")
        assert len(await listed(dispatcher)) == (1 if action == "allow" else 0)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_a_reminders_own_turn_asks_before_it_makes_another(tmp_path: Path, mode: str) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        permissions(instance, f'mode = "{mode}"\n')
        stored(instance)
        model = ScriptedModel([using("reminder_create", prompt="Again.", delay="1h")])
        dispatcher = runtime(instance, model, clock)

        await fire(dispatcher, clock, timedelta(hours=1))

        [asked] = [
            event.payload
            for event in every_event(EventLog(instance.manifest.state_dir))
            if isinstance(event.payload, ApprovalRequested)
        ]
        assert (asked.name, asked.rule) == ("reminder_create", f"mode.{mode}.write")
        assert await listed(dispatcher) == []

    asyncio.run(scenario())


def test_a_reminders_own_turn_in_full_access_makes_another_as_any_write(tmp_path: Path) -> None:
    async def scenario() -> None:
        clock = FakeClock(NOW)
        instance = instance_at(tmp_path)
        permissions(instance, 'mode = "full-access"\n')
        stored(instance)
        model = ScriptedModel([using("reminder_create", prompt="Again.", delay="1h"), done()])
        dispatcher = runtime(instance, model, clock)

        await fire(dispatcher, clock, timedelta(hours=1))

        events = every_event(EventLog(instance.manifest.state_dir))
        assert gate_of(events, "reminder_create") == ("allow", "mode.full-access.write")
        assert len(await listed(dispatcher)) == 1

    asyncio.run(scenario())


def test_a_routine_turn_asks_before_it_makes_a_reminder(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nmode: ask")
        model = ScriptedModel([using("reminder_create", prompt="Check.", delay="1h")])
        dispatcher = runtime(instance, model, FakeClock(NOW))

        accepted = await call(dispatcher, "routine.run", name="news")
        assert isinstance(accepted, AcceptedResult), accepted
        stop = await next_stop(dispatcher, accepted.thread_id)

        assert isinstance(stop.payload, ApprovalRequested)
        assert (stop.payload.name, stop.payload.rule) == ("reminder_create", "mode.ask.write")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "rule", "stop"),
    [("full-access", "ask", "ask"), ("read-only", "allow", "allow"), ("ask", "deny", "deny")],
)
def test_a_permissions_rule_for_a_reminder_tool_overrides_its_default(
    tmp_path: Path, mode: str, rule: str, stop: str
) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        permissions(instance, f'mode = "{mode}"\n\n[tools]\nreminder_create = "{rule}"\n')
        model = ScriptedModel([using("reminder_create", prompt="Check.", delay="1h"), done()])
        dispatcher = runtime(instance, model, FakeClock(NOW))

        _, events = await user_turn(dispatcher)

        if stop == "ask":
            [asked] = events
            assert isinstance(asked.payload, ApprovalRequested)
            assert asked.payload.rule == "tools.reminder_create"
        else:
            assert gate_of(events, "reminder_create") == (stop, "tools.reminder_create")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "user_started", "asks"),
    [
        (PermissionMode.ASK, True, False),
        (PermissionMode.AUTO, True, False),
        (PermissionMode.ASK, False, True),
        (PermissionMode.AUTO, False, True),
        (PermissionMode.FULL_ACCESS, False, False),
    ],
)
def test_code_mode_calls_the_reminder_writes_as_the_turn_would(
    tmp_path: Path, mode: PermissionMode, user_started: bool, asks: bool
) -> None:
    writes = [tool for tool in reminder_tools() if tool.write]

    assert [
        asks_every_call(SHIPPED_POLICY, mode, tool, tmp_path, user_started=user_started)
        for tool in writes
    ] == [asks] * 3
