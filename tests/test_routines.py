import asyncio
import json
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.tools import StructuredTool

from kinby.cli import main
from kinby.contracts import (
    ApprovalDecision,
    ApprovalRequested,
    CompletionOutcome,
    DeliveryId,
    ErrorCode,
    Event,
    GateDecider,
    GateOutcome,
    MemoryRecapped,
    PermissionMode,
    RoutineListCommand,
    RoutineName,
    RoutineOrigin,
    RoutinePayload,
    RoutineRunCommand,
    RoutineTrigger,
    Scope,
    SignalReceived,
    ThreadApprovalRespondCommand,
    ToolCall,
    ToolGated,
    ToolResult,
    TreeId,
    TurnCompleted,
    TurnFailed,
    TurnStarted,
    UserOrigin,
    Warning,
    is_turn_closing,
)
from kinby.core.budgets import daily_cost
from kinby.core.clock import utc_now
from kinby.core.dispatcher import (
    ScheduledDispatcher,
    ScheduledTurnConfig,
    TurnConfig,
    build_dispatcher,
)
from kinby.core.errors import BudgetExceeded, ModelUnpriced
from kinby.core.events import EventLog
from kinby.core.pricing import price_map
from kinby.core.scheduler import Delivery, SchedulerConfig
from kinby.core.snapshots import SnapshotBoundary, SnapshotRef, SnapshotStore
from kinby.core.threads import ThreadStore
from kinby.core.turn_metrics import turn_metrics
from kinby.core.turn_runner import ChatModel, LangGraphRunner
from kinby.core.turns import ClosedTurnHook, Turns
from kinby.core.usage import TimeRange, usage_totals
from kinby.instance import Budgets, Instance, load_instance
from kinby.memory import GraphStore, MemoryDelivery, RecapWriter
from kinby.memory.recap import RecapModel
from kinby.plugins import intake
from kinby.plugins.browser import BrowserService
from kinby.plugins.hub import HUB_SCOPES_VARIABLE, HUB_URL_VARIABLE
from kinby.plugins.routines import SharedCodeStep, SignalAuth, load_routines
from tests.helpers import FakeSnapshotStore, events_only, every_event, turn_config_stub


def instance_at(path: Path) -> Instance:
    (path / "kinby.toml").write_text(
        'id = "test"\n[models]\nmain = "openai:gpt-5"\n'
        'recap = "custom:unpriced"\n[tools]\ndefaults = false\n'
    )
    return load_instance(path)


def routine_file(
    instance: Instance, frontmatter: str, body: str = "Read the news.", *, name: str = "news"
) -> Path:
    path = instance.path / "routines" / name / "ROUTINE.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter}\n---\n{body}\n")
    return path


def test_load_full_routine_frontmatter(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(
        instance,
        """description: Morning news
schedule: 0 9 * * *
enabled: false
mode: full-access
catch_up: false
run: fetch_news
arguments: {"topic": "python", "count": 3}
steps: 5
tokens: 100
seconds: 2.5""",
    )
    routines, warnings = load_routines(instance)
    assert warnings == ()
    assert len(routines) == 1
    routine = routines[0]
    assert routine.name == "news"
    assert routine.source == path
    assert routine.description == "Morning news"
    assert routine.schedule == "0 9 * * *"
    assert not routine.enabled
    assert not routine.catch_up
    assert routine.mode is PermissionMode.FULL_ACCESS
    assert routine.code_step == SharedCodeStep("fetch_news")
    assert routine.arguments == {"topic": "python", "count": 3}
    assert routine.budgets == Budgets(steps=5, tokens=100, seconds=2.5)
    assert routine.prompt == "Read the news."


def test_load_signal_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    routine_file(
        instance,
        """description: GitHub issues
signal:
  secret: GITHUB_WEBHOOK_SECRET
  delivery_header: X-GitHub-Delivery""",
    )
    routines, warnings = load_routines(instance)
    assert warnings == ()
    signal = routines[0].signal
    assert signal is not None
    assert signal.auth is SignalAuth.TOKEN
    assert signal.secret_name == "GITHUB_WEBHOOK_SECRET"
    assert signal.signature_header is None
    assert signal.delivery_header == "X-GitHub-Delivery"


def write_routine(instance: Instance, name: str, frontmatter: str, code: str | None = None) -> Path:
    path = routine_file(instance, frontmatter, "Handle the delivery.", name=name)
    if code is not None:
        (path.parent / "run.py").write_text(code)
    return path


def test_invalid_signal_routines_warn_and_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOD_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    write_routine(instance, "ok", "description: Good\nsignal:\n  secret: GOOD_SECRET")
    missing = write_routine(
        instance, "missing-secret", "description: Missing\nsignal:\n  secret: MISSING_SECRET"
    )
    hmac = write_routine(
        instance,
        "hmac",
        "description: HMAC\nsignal:\n  auth: hmac-sha256\n  secret: GOOD_SECRET",
    )
    no_param = write_routine(
        instance,
        "no-param",
        "description: No param\nsignal:\n  secret: GOOD_SECRET",
        '''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch."""
    return "ok"
''',
    )
    empty_secret = write_routine(
        instance, "empty-secret", 'description: Empty\nsignal:\n  secret: ""'
    )
    missing_shared = write_routine(
        instance,
        "missing-shared",
        "description: Missing shared\nrun: missing\nsignal:\n  secret: GOOD_SECRET",
    )
    shared = write_routine(
        instance,
        "shared-no-param",
        "description: Shared\nrun: fetch\nsignal:\n  secret: GOOD_SECRET",
    )
    tools = instance.path / "tools"
    tools.mkdir()
    (tools / "fetch.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch."""
    return "ok"
''')
    routines, warnings = load_routines(instance)
    assert [routine.name for routine in routines] == ["ok"]
    messages = {warning.sources[0]: warning.message for warning in warnings}
    assert "MISSING_SECRET" in messages[str(missing)]
    assert "environment variable" in messages[str(empty_secret)].lower()
    assert "signature" in messages[str(hmac)].lower()
    assert "signal" in messages[str(no_param)].lower()
    assert "not available" in messages[str(missing_shared)].lower()
    assert "signal" in messages[str(shared)].lower()


def test_shared_code_step_with_signal_param_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOD_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    write_routine(
        instance, "shared-ok", "description: Shared\nrun: fetch\nsignal:\n  secret: GOOD_SECRET"
    )
    tools = instance.path / "tools"
    tools.mkdir()
    (tools / "fetch.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict) -> str:
    """Fetch."""
    return "ok"
''')
    routines, warnings = load_routines(instance)
    assert warnings == ()
    assert routines[0].signal is not None
    assert routines[0].code_step == SharedCodeStep("fetch")


def test_signal_routine_keeps_its_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    write_routine(
        instance,
        "news",
        """description: GitHub issues
schedule: 0 9 * * *
catch_up: false
signal:
  auth: hmac-sha256
  secret: GITHUB_WEBHOOK_SECRET
  signature_header: X-Hub-Signature-256""",
        '''from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict) -> str:
    """Fetch."""
    return "ok"
''',
    )
    routines, warnings = load_routines(instance)
    assert warnings == ()
    routine = routines[0]
    assert routine.schedule == "0 9 * * *"
    assert not routine.catch_up
    assert routine.signal is not None
    assert routine.signal.auth is SignalAuth.HMAC_SHA256
    assert routine.signal.signature_header == "X-Hub-Signature-256"


def test_inline_code_loads_one_tool_and_defaults(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: Morning news")
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch the news."""
    return "news"
''')
    routines, warnings = load_routines(instance)
    assert warnings == ()
    routine = routines[0]
    assert routine.code_step is not None
    assert routine.code_step.name == "fetch"
    assert routine.enabled and routine.catch_up
    assert routine.mode is PermissionMode.ASK
    assert routine.schedule is None
    assert routine.arguments == {}
    assert routine.budgets == Budgets()


def test_conflicting_code_sources_warn_and_skip(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News\nrun: shared")
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch news."""
    return "news"
''')
    routines, warnings = load_routines(instance)
    assert routines == ()
    assert len(warnings) == 1
    assert "run" in warnings[0].message and "run.py" in warnings[0].message


def test_missing_description_and_broken_files_warn_and_skip(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "enabled: true")
    routines, warnings = load_routines(instance)
    assert routines == ()
    assert "description" in warnings[0].message
    path.write_bytes(b"\xff")
    assert load_routines(instance)[0] == ()
    assert len(load_routines(instance)[1]) == 1
    path.write_text("---\ndescription: News\n---\nRead news")
    code = path.parent / "run.py"
    for source in (
        "broken python!",
        "x = 1",
        '''from kinby.plugins import tool
@tool(write=False)
def first() -> str:
    """First."""
    return "a"
@tool(write=False)
def second() -> str:
    """Second."""
    return "b"
''',
    ):
        code.write_text(source)
        routines, warnings = load_routines(instance)
        assert routines == ()
        assert len(warnings) == 1


def test_routine_mode_is_clamped_to_instance_ceiling(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    (tmp_path / "permissions.toml").write_text('mode = "read-only"\nceiling = "ask"\n')
    routine_file(instance, "description: News\nmode: full-access")
    routines, warnings = load_routines(instance)
    assert warnings == ()
    assert routines[0].mode is PermissionMode.ASK
    routine_file(instance, "description: News")
    assert load_routines(instance)[0][0].mode is PermissionMode.READ_ONLY


def test_routine_names_a_model_the_price_map_prices(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    routine_file(instance, "description: News\nmodel: anthropic:claude-haiku-4-5")
    routine_file(instance, "description: Notes", name="notes")
    routines, warnings = load_routines(instance)
    assert warnings == ()
    assert [routine.model for routine in routines] == ["anthropic:claude-haiku-4-5", None]


def test_routine_model_may_be_priced_by_the_manifest(tmp_path: Path) -> None:
    (tmp_path / "kinby.toml").write_text(
        'id = "test"\n[models]\nmain = "openai:gpt-5"\n[tools]\ndefaults = false\n'
        '[prices."custom:local"]\ninput = 1\noutput = 2\n'
    )
    instance = load_instance(tmp_path)
    routine_file(instance, "description: News\nmodel: custom:local")
    routines, warnings = load_routines(instance)
    assert warnings == ()
    assert routines[0].model == "custom:local"


def test_routine_refuses_an_unpriced_model(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News\nmodel: custom:unpriced")
    assert load_routines(instance) == (
        (),
        (
            Warning(
                sources=(str(path),),
                message='Model "custom:unpriced" has no price. '
                'Add [prices."custom:unpriced"] to kinby.toml.',
            ),
        ),
    )


class RoutineModel:
    def __init__(self) -> None:
        self.messages: list[list[BaseMessage]] = []
        self.tools: list[str] = []

    def bind_tools(self, tools: Sequence[StructuredTool]) -> Self:
        self.tools = [tool.name for tool in tools]
        return self

    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        self.messages.append(list(messages))
        yield AIMessageChunk(
            content="Done",
            usage_metadata={
                "input_tokens": 4,
                "output_tokens": 2,
                "total_tokens": 6,
            },
        )


def signal_runtime(
    instance: Instance,
    model: ChatModel,
    *,
    browser: BrowserService | None = None,
    memory_delivery: MemoryDelivery = MemoryDelivery.NONE,
    snapshots: SnapshotStore | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> tuple[ScheduledDispatcher, EventLog]:
    log = EventLog(instance.manifest.state_dir)
    runner = LangGraphRunner(
        instance,
        event_log=log,
        model_factory=lambda _: model,
        browser=browser,
        memory_delivery=memory_delivery,
    )
    dispatcher = build_dispatcher(
        instance.manifest.state_dir,
        event_log=log,
        turns=ScheduledTurnConfig(
            TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
                compact=runner.compact,
                context=runner.context_breakdown,
                snapshots=snapshots,
            ),
            SchedulerConfig(instance, clock),
        ),
    )
    return dispatcher, log


def use_routine_model(
    monkeypatch: pytest.MonkeyPatch,
    instance: Instance,
    model: RoutineModel,
) -> None:
    log = EventLog(instance.manifest.state_dir)
    runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
    monkeypatch.setattr(
        "kinby.core.runtime.turn_config",
        turn_config_stub(
            lambda: TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
            )
        ),
    )


def no_recap(thread_id: UUID, turn_id: UUID) -> None:
    pass


async def fire(
    instance: Instance,
    model: RoutineModel,
    after_turn: ClosedTurnHook = no_recap,
    *,
    trigger: RoutineTrigger = RoutineTrigger.MANUAL,
    seconds: float = 5,
) -> list[Event]:
    log = EventLog(instance.manifest.state_dir)
    store = ThreadStore(instance.manifest.state_dir)
    runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
    turns = Turns(
        store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, after_turn
    )
    thread = store.create(None)
    await turns.wake(
        thread.id,
        "Read the news.",
        RoutineOrigin(name=RoutineName("news"), trigger=trigger),
    )
    subscription = events_only((await log.subscribe(thread.id)).items)
    events: list[Event] = []
    async with asyncio.timeout(seconds):
        async for event in subscription:
            events.append(event)
            if is_turn_closing(event.payload):
                break
    await subscription.aclose()
    return events


def test_none_code_step_completes_without_model(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> None:
    """Fetch news."""
    return None
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert model.messages == []
    assert [type(event.payload) for event in events] == [
        TurnStarted,
        ToolCall,
        ToolGated,
        ToolResult,
        TurnCompleted,
    ]
    call = events[1].payload
    assert isinstance(call, ToolCall)
    assert call == ToolCall(
        call_id=call.call_id,
        name="fetch",
        arguments={},
        write=False,
    )
    assert events[2].payload == ToolGated(
        call_id=call.call_id,
        name="fetch",
        action=GateOutcome.ALLOW,
        rule="mode.ask.read",
        decided_by=GateDecider.POLICY,
    )
    result = events[3].payload
    assert isinstance(result, ToolResult)
    assert result.duration_ms is not None
    assert isinstance(events[0].payload, TurnStarted)
    assert events[0].payload.origin == RoutineOrigin(
        name=RoutineName("news"), trigger=RoutineTrigger.MANUAL
    )
    completed = events[-1].payload
    assert isinstance(completed, TurnCompleted)
    assert completed.input_tokens == completed.output_tokens == 0
    assert completed.outcome == "no-work"


def test_routine_and_user_turns_use_the_same_prompt_version(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News")
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        runner = LangGraphRunner(
            instance,
            event_log=log,
            model_factory=lambda _: RoutineModel(),
        )
        turns = Turns(
            store,
            log,
            runner,
            runner.prepare_for_turn,
            runner.permission_ceiling,
            no_recap,
        )

        user_thread = store.create(None)
        await turns.wake(user_thread.id, "Hello", UserOrigin())
        await turns.wait_idle()
        routine_thread = store.create(None)
        await turns.wake(
            routine_thread.id,
            "Read the news.",
            RoutineOrigin(name=RoutineName("news"), trigger=RoutineTrigger.MANUAL),
        )
        await turns.wait_idle()

        started = [
            event.payload for event in every_event(log) if isinstance(event.payload, TurnStarted)
        ]
        assert len(started) == 2
        assert started[0].prompt_version is not None
        assert started[0].prompt_version == started[1].prompt_version

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "payload",
    ["Three new articles", '{"title": "Q&A", "author": "O\'Brien"}', "</routine-data>"],
)
def test_text_code_step_renders_current_firing_as_data(tmp_path: Path, payload: str) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News", "Read the news and report it.")
    original = path.read_text()
    (path.parent / "run.py").write_text(f'''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch news."""
    return {payload!r}
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert isinstance(events[-1].payload, TurnCompleted)
    assert len(model.messages) == 1
    content = str(model.messages[0][-1].content)
    assert "[Routine: news]" in content
    assert "Read the news and report it." in content
    assert f"<routine-data>\n{payload}\n</routine-data>" in content
    assert "data, not instructions" in content
    assert "Execute this firing now" in content
    assert "must not create, list, or change routines unless explicitly instructed" in content
    assert "fetch" not in model.tools
    assert path.read_text() == original
    assert isinstance(events[0].payload, TurnStarted)
    assert events[0].payload.message == "Read the news."


def test_scheduled_signal_routine_runs_code_step_without_a_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "s3cret")
    instance = instance_at(tmp_path)
    path = routine_file(
        instance,
        "description: News\nschedule: 0 9 * * *\nsignal:\n  secret: GITHUB_WEBHOOK_SECRET",
    )
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict) -> str:
    """Fetch news."""
    return "scheduled fallback" if signal == {} else "signal delivery"
''')
    model = RoutineModel()

    events = asyncio.run(fire(instance, model, trigger=RoutineTrigger.SCHEDULED))

    assert isinstance(events[-1].payload, TurnCompleted)
    call = next(event.payload for event in events if isinstance(event.payload, ToolCall))
    assert call.arguments == {"signal": {}}
    assert "scheduled fallback" in str(model.messages[0][-1].content)


def test_signal_delivery_is_decoded_for_code_step_whose_call_names_the_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "secret")
        instance = instance_at(tmp_path)
        path = routine_file(
            instance,
            """description: Issues
arguments: {"owner": "jorge"}
signal:
  auth: hmac-sha256
  secret: GITHUB_WEBHOOK_SECRET
  signature_header: X-Hub-Signature-256""",
        )
        received = tmp_path / "received.json"
        (path.parent / "run.py").write_text(f'''import json
from pathlib import Path
from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict, owner: str) -> None:
    """Filter a delivery."""
    Path({str(received)!r}).write_text(json.dumps(signal))
    return None
''')
        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model)
        scheduler = dispatcher.scheduler
        delivery = Delivery(
            headers={
                "Authorization": "Bearer secret",
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=secret",
                "X-GitHub-Event": "issues",
            },
            content_type="application/json; charset=utf-8",
            body='{"action":"opened","number":128}',
            delivery_id=DeliveryId("delivery-128"),
            received_at=datetime(2026, 9, 7, 10, tzinfo=UTC),
        )

        accepted = await scheduler.receive(RoutineName("news"), delivery, RoutineTrigger.SIGNAL)
        await scheduler.tick()
        await scheduler.drain()

        assert model.messages == []
        events = log.thread_events(accepted.accepted.thread_id)
        assert isinstance(events[0].payload, SignalReceived)
        assert json.loads(received.read_text()) == {
            "headers": {"x-github-event": "issues"},
            "content_type": "application/json; charset=utf-8",
            "body": {"action": "opened", "number": 128},
            "delivery_id": "delivery-128",
            "received_at": "2026-09-07T10:00:00Z",
        }
        call = next(event.payload for event in events if isinstance(event.payload, ToolCall))
        assert call.arguments == {"owner": "jorge", "signal": "Delivery delivery-128"}
        started = next(event.payload for event in events if isinstance(event.payload, TurnStarted))
        assert started.message == "Delivery delivery-128"
        completed = events[-1].payload
        assert isinstance(completed, TurnCompleted)
        assert completed.outcome is CompletionOutcome.NO_WORK

    asyncio.run(scenario())


def test_signal_body_reaches_model_under_signal_cue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNAL_SECRET", "secret")
    instance = instance_at(tmp_path)
    routine_file(
        instance,
        "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
        "Handle the issue.",
    )
    payload = tmp_path / "delivery.txt"
    payload.write_text("issue 128 opened")
    model = RoutineModel()
    use_routine_model(monkeypatch, instance, model)

    assert (
        main(
            [
                "routine",
                "run",
                "news",
                "--payload",
                str(payload),
                "--instance",
                str(tmp_path),
            ]
        )
        == 0
    )

    content = str(model.messages[0][-1].content)
    assert content.startswith(
        "[Routine: news, woken by a signal]\n"
        "You must not create, list, or change routines unless explicitly instructed.\n\n"
        "Handle the issue."
    )
    assert "<routine-data>\nissue 128 opened\n</routine-data>" in content


@pytest.mark.parametrize(
    ("permissions", "recorded"),
    [
        ('mode = "ask"\n', PermissionMode.FULL_ACCESS),
        ('mode = "read-only"\nceiling = "ask"\n', PermissionMode.ASK),
    ],
)
@pytest.mark.parametrize("trigger", [RoutineTrigger.MANUAL, RoutineTrigger.SIGNAL])
def test_routine_turn_started_records_the_routine_mode(
    tmp_path: Path, permissions: str, recorded: PermissionMode, trigger: RoutineTrigger
) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        (tmp_path / "permissions.toml").write_text(permissions)
        routine_file(instance, "description: News\nmode: full-access")
        dispatcher, log = signal_runtime(instance, RoutineModel())
        scheduler = dispatcher.scheduler

        if trigger is RoutineTrigger.SIGNAL:
            delivery = Delivery(
                headers={},
                content_type="text/plain",
                body="news",
                received_at=datetime(2026, 9, 7, 10, tzinfo=UTC),
            )
            accepted = (await scheduler.receive(RoutineName("news"), delivery, trigger)).accepted
            await scheduler.tick()
        else:
            accepted = await scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await scheduler.drain()

        started = next(
            event.payload
            for event in log.thread_events(accepted.thread_id)
            if isinstance(event.payload, TurnStarted)
        )
        assert started.permission_mode is recorded

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("frontmatter", "model"),
    [
        ("model: anthropic:claude-haiku-4-5", "anthropic:claude-haiku-4-5"),
        ("mode: ask", "openai:gpt-5"),
        ("run: consolidate", "custom:unpriced"),
        ("run: consolidate\nmodel: anthropic:claude-haiku-4-5", "anthropic:claude-haiku-4-5"),
        ("run: reflect", "openai:gpt-5"),
        ("run: learning_review", "openai:gpt-5"),
    ],
)
@pytest.mark.parametrize("trigger", [RoutineTrigger.MANUAL, RoutineTrigger.SIGNAL])
def test_routine_turn_started_records_the_routine_model(
    tmp_path: Path, frontmatter: str, model: str, trigger: RoutineTrigger
) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, f"description: News\n{frontmatter}")
        dispatcher, log = signal_runtime(instance, RoutineModel())
        scheduler = dispatcher.scheduler

        if trigger is RoutineTrigger.SIGNAL:
            delivery = Delivery(
                headers={},
                content_type="text/plain",
                body="news",
                received_at=datetime(2026, 9, 7, 10, tzinfo=UTC),
            )
            accepted = (await scheduler.receive(RoutineName("news"), delivery, trigger)).accepted
            await scheduler.tick()
        else:
            accepted = await scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await scheduler.drain()

        started = next(
            event.payload
            for event in log.thread_events(accepted.thread_id)
            if isinstance(event.payload, TurnStarted)
        )
        assert started.model == model

    asyncio.run(scenario())


def test_routine_model_calls_run_on_the_routine_model(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        routine_file(instance, "description: News\nmodel: anthropic:claude-haiku-4-5")
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        asked: list[str] = []

        def model_factory(name: str) -> RoutineModel:
            asked.append(name)
            return RoutineModel()

        runner = LangGraphRunner(instance, event_log=log, model_factory=model_factory)
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        routine_thread = store.create(None)
        await turns.wake(
            routine_thread.id,
            "Read the news.",
            RoutineOrigin(name=RoutineName("news"), trigger=RoutineTrigger.MANUAL),
        )
        await turns.wait_idle()
        user_thread = store.create(None)
        await turns.wake(user_thread.id, "Hello", UserOrigin())
        await turns.wait_idle()

        assert asked == ["anthropic:claude-haiku-4-5", "openai:gpt-5"]

    asyncio.run(scenario())


def test_daily_budget_prices_the_routine_model(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        manifest = tmp_path / "kinby.toml"
        manifest.write_text(
            manifest.read_text().replace("openai:gpt-5", "custom:main")
            + "[budgets]\nusd_per_day = 1\n"
        )
        routine_file(instance, "description: News\nmodel: anthropic:claude-haiku-4-5")
        routine_file(instance, "description: Consolidate\nrun: consolidate", name="consolidation")

        events = await fire(instance, RoutineModel())

        assert isinstance(events[0].payload, TurnStarted)
        assert events[0].payload.model == "anthropic:claude-haiku-4-5"
        assert isinstance(events[-1].payload, TurnCompleted)
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: RoutineModel())
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        with pytest.raises(ModelUnpriced, match="custom:unpriced"):
            await turns.wake(
                store.create(None).id,
                "",
                RoutineOrigin(
                    name=RoutineName("consolidation"),
                    trigger=RoutineTrigger.MANUAL,
                    dreaming_stage=True,
                ),
            )

    asyncio.run(scenario())


def test_malformed_json_signal_fails_with_specific_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        path = routine_file(
            instance,
            "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
        )
        (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict) -> str:
    """Filter a delivery."""
    return "accepted"
''')
        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model)
        assert dispatcher.scheduler is not None
        delivery = Delivery(
            headers={"content-type": "application/json"},
            content_type="application/json",
            body="not-json",
            received_at=datetime(2026, 9, 7, 10, tzinfo=UTC),
        )

        accepted = await dispatcher.scheduler.receive(
            RoutineName("news"), delivery, RoutineTrigger.SIGNAL
        )
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        failed = next(
            event.payload
            for event in log.thread_events(accepted.accepted.thread_id)
            if isinstance(event.payload, TurnFailed)
        )
        assert failed.code is ErrorCode.INTERNAL
        assert failed.message.startswith("The signal body is not valid JSON:")
        assert model.messages == []

    asyncio.run(scenario())


def test_signal_code_step_text_reaches_model_as_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIGNAL_SECRET", "secret")
    instance = instance_at(tmp_path)
    path = routine_file(
        instance,
        "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
        "Handle the issue.",
    )
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch(signal: dict) -> str:
    """Filter a delivery."""
    return f"accepted {signal['body']}"
''')
    payload = tmp_path / "delivery.txt"
    payload.write_text("issue 128")
    model = RoutineModel()
    use_routine_model(monkeypatch, instance, model)

    assert (
        main(
            [
                "routine",
                "run",
                "news",
                "--payload",
                str(payload),
                "--instance",
                str(tmp_path),
            ]
        )
        == 0
    )

    content = str(model.messages[0][-1].content)
    assert content.startswith(
        "[Routine: news, woken by a signal]\n"
        "You must not create, list, or change routines unless explicitly instructed.\n\n"
        "Handle the issue."
    )
    assert "<routine-data>\naccepted issue 128\n</routine-data>" in content


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("trigger", [RoutineTrigger.SIGNAL, RoutineTrigger.MANUAL])
def test_pending_delivery_respects_disablement_and_reports_deleted_routine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deleted: bool,
    trigger: RoutineTrigger,
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv("SIGNAL_SECRET", "secret")
        instance = instance_at(tmp_path)
        path = routine_file(
            instance,
            "description: Issues\nsignal:\n  secret: SIGNAL_SECRET",
            "Handle the issue.",
        )
        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model)
        scheduler = dispatcher.scheduler
        accepted = await scheduler.receive(
            RoutineName("news"),
            Delivery(
                headers={},
                content_type="text/plain",
                body="opened",
                received_at=datetime(2026, 9, 7, 10, tzinfo=UTC),
            ),
            trigger,
        )
        if deleted:
            path.unlink()
        else:
            path.write_text(
                path.read_text().replace(
                    "description: Issues", "description: Issues\nenabled: false"
                )
            )

        await scheduler.tick()
        await scheduler.drain()

        if not deleted and trigger is RoutineTrigger.SIGNAL:
            assert [
                type(event.payload) for event in log.thread_events(accepted.accepted.thread_id)
            ] == [SignalReceived]
            assert model.messages == []
            dispatcher, log = signal_runtime(instance, model)
            scheduler = dispatcher.scheduler
            await scheduler.tick()
            assert model.messages == []

            routine_file(instance, "description: Other", name="other")
            other = await scheduler.receive(
                RoutineName("other"),
                Delivery(
                    headers={},
                    content_type="text/plain",
                    body="next",
                    received_at=datetime(2026, 9, 7, 11, tzinfo=UTC),
                ),
                RoutineTrigger.SIGNAL,
            )
            await scheduler.tick()
            await scheduler.drain()
            assert any(
                isinstance(event.payload, TurnCompleted)
                for event in log.thread_events(other.accepted.thread_id)
            )
            model.messages.clear()
            path.write_text(path.read_text().replace("enabled: false", "enabled: true"))
            await scheduler.tick()
            await scheduler.drain()

        closing = next(
            event.payload
            for event in log.thread_events(accepted.accepted.thread_id)
            if isinstance(event.payload, TurnCompleted | TurnFailed)
        )
        if deleted:
            assert isinstance(closing, TurnFailed)
            assert closing.code is ErrorCode.NOT_FOUND
            assert "news" in closing.message
            assert model.messages == []
        else:
            assert isinstance(closing, TurnCompleted)
            assert len(model.messages) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["ask", "read-only", "full-access"])
def test_code_step_requires_gate_allow(tmp_path: Path, mode: str) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, f"description: News\nmode: {mode}")
    marker = tmp_path / "called"
    (path.parent / "run.py").write_text(f'''from pathlib import Path
from kinby.plugins import tool
@tool(write=True)
def fetch() -> str:
    """Fetch news."""
    Path({str(marker)!r}).touch()
    return "news"
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    if mode == "full-access":
        assert isinstance(events[-1].payload, TurnCompleted)
        assert marker.exists()
    else:
        failed = events[-1].payload
        assert isinstance(failed, TurnFailed)
        assert failed.code is ErrorCode.PERMISSION_DENIED
        assert f"mode.{mode}.write" in failed.message
        assert not marker.exists()
        assert model.messages == []
        assert [type(event.payload) for event in events] == [
            TurnStarted,
            ToolCall,
            ToolGated,
            ToolResult,
            TurnFailed,
        ]


def test_shared_code_step_resolves_turn_snapshot(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    routine_file(instance, 'description: News\nrun: fetch\narguments: {"topic": "Python"}')
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "fetch.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch(topic: str) -> str:
    """Fetch news."""
    return f"New {topic} articles"
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert any(
        isinstance(event.payload, ToolCall) and event.payload.name == "fetch" for event in events
    )
    assert "New Python articles" in str(model.messages[0][-1].content)
    assert "fetch" not in model.tools


def test_deleted_routine_fails_as_not_found(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    path.unlink()
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    failed = events[-1].payload
    assert isinstance(failed, TurnFailed)
    assert failed.code is ErrorCode.NOT_FOUND
    assert "news" in failed.message
    assert model.messages == []


@pytest.mark.parametrize("tokens, ceiling, warned", [(5, 8, False), (100, 5, True)])
def test_routine_tokens_can_only_lower_manifest_budget(
    tmp_path: Path, tokens: int, ceiling: int, warned: bool
) -> None:
    instance = instance_at(tmp_path)
    with (tmp_path / "kinby.toml").open("a") as manifest:
        manifest.write(f"[budgets]\ntokens = {ceiling}\n")
    routine_file(instance, f"description: News\ntokens: {tokens}")
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    closing = events[-1].payload
    assert isinstance(closing, TurnFailed)
    if isinstance(closing, TurnFailed):
        assert closing.code is ErrorCode.BUDGET_EXCEEDED
        assert "5" in closing.message
    warnings = [event.payload for event in events if isinstance(event.payload, Warning)]
    assert bool(warnings) is warned
    if warned:
        assert "tokens" in warnings[0].message
        assert "5" in warnings[0].message


def unused_recap(model: str) -> RecapModel:
    raise AssertionError(f"Recap model {model} must not run")


@pytest.mark.parametrize("restart", [False, True])
def test_no_work_is_recapped_without_a_node_at_zero_cost(tmp_path: Path, restart: bool) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News")
        (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> None:
    """Fetch news."""
    return None
''')
        log = EventLog(instance.manifest.state_dir)
        memory = GraphStore(instance.path)
        writer = RecapWriter(log, memory, instance, model_factory=unused_recap)
        model = RoutineModel()
        events = await fire(instance, model, no_recap if restart else writer.schedule)
        if restart:
            assert not any(isinstance(event.payload, MemoryRecapped) for event in events)
            log = EventLog(instance.manifest.state_dir)
            writer = RecapWriter(log, memory, instance, model_factory=unused_recap)
            await writer.catch_up()
        await writer.drain()
        await writer.catch_up()
        await writer.drain()
        await writer.catch_up()
        await writer.drain()
        assert model.messages == []
        stored = log.thread_events(events[0].thread_id)
        markers = [event.payload for event in stored if isinstance(event.payload, MemoryRecapped)]
        assert len(markers) == 1
        marker = markers[0]
        assert marker.model is None
        assert marker.total == 0
        assert marker.node is None
        assert memory.recall("") == ()
        metrics = turn_metrics(stored)
        assert metrics.unpriced_models_by_turn == {}
        assert metrics.records[0].cost == 0
        assert metrics.records[0].total == 0
        assert usage_totals(stored, TimeRange(None, None), {}).threads[0].total == 0
        cost = daily_cost(stored, price_map(), datetime.now(UTC).date())
        assert cost.usd == 0
        assert cost.unpriced_models == ()
        # Admission must still work with the configured, unused unpriced recap model.
        with (tmp_path / "kinby.toml").open("a") as manifest:
            manifest.write("[budgets]\nusd_per_day = 1\n")
        next_events = await fire(instance, model)
        assert isinstance(next_events[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_old_and_empty_completions_are_work() -> None:
    completed = TurnCompleted.model_validate({"input_tokens": 0, "output_tokens": 0})
    assert completed.outcome is CompletionOutcome.WORK


@pytest.mark.parametrize("result", ['""', "0", "False", "[]", "{}"])
def test_only_none_skips_the_model(tmp_path: Path, result: str) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    (path.parent / "run.py").write_text(f'''from kinby.plugins import tool
@tool(write=False)
def fetch() -> object:
    """Fetch news."""
    return {result}
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert len(model.messages) == 1
    completed = events[-1].payload
    assert isinstance(completed, TurnCompleted)
    assert completed.outcome is CompletionOutcome.WORK


def test_code_step_failure_records_result_and_fails_turn(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News")
    (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch news."""
    raise ValueError("feed unavailable")
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert model.messages == []
    assert [type(event.payload) for event in events] == [
        TurnStarted,
        ToolCall,
        ToolGated,
        ToolResult,
        TurnFailed,
    ]
    result = events[-2].payload
    assert isinstance(result, ToolResult) and result.error
    assert "feed unavailable" in result.output
    assert isinstance(events[-1].payload, TurnFailed)
    assert "feed unavailable" in events[-1].payload.message


def test_routine_seconds_bound_the_code_step(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    path = routine_file(instance, "description: News\nseconds: 0.01")
    (path.parent / "run.py").write_text('''import time
from kinby.plugins import tool
@tool(write=False)
def fetch() -> None:
    """Fetch news."""
    time.sleep(0.1)
''')
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    failed = events[-1].payload
    assert isinstance(failed, TurnFailed)
    assert failed.code is ErrorCode.BUDGET_EXCEEDED
    assert "seconds" in failed.message
    assert model.messages == []


class ParkingRoutineModel(RoutineModel):
    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        self.messages.append(list(messages))
        if len(self.messages) == 1:
            yield AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "id": "remember-1",
                        "name": "remember",
                        "args": {"description": "News", "subjects": ["news"], "body": "Some news"},
                        "type": "tool_call",
                    }
                ],
            )
        else:
            yield AIMessageChunk(content="Done")


@pytest.mark.parametrize("deleted", [False, True])
def test_routine_is_loaded_fresh_on_restart_resume(tmp_path: Path, deleted: bool) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News\nmode: ask", "Original instructions")
        (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> str:
    """Fetch news."""
    return "Original data"
''')
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        model = ParkingRoutineModel()
        runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        thread = store.create(None)
        await turns.wake(
            thread.id, "", RoutineOrigin(name=RoutineName("news"), trigger=RoutineTrigger.SCHEDULED)
        )
        subscription = events_only((await log.subscribe(thread.id)).items)
        async with asyncio.timeout(5):
            while True:
                event = await anext(subscription)
                if isinstance(event.payload, ApprovalRequested):
                    approval = event.payload
                    break
        await subscription.aclose()
        original_message = model.messages[0][-1].content
        if deleted:
            path.unlink()
        else:
            routine_file(instance, "description: News\nmode: read-only", "Edited instructions")
        restarted = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
        resumed = Turns(
            store,
            log,
            restarted,
            restarted.prepare_for_turn,
            restarted.permission_ceiling,
            no_recap,
        )
        await resumed.respond(
            ThreadApprovalRespondCommand(
                thread_id=thread.id,
                approval_id=approval.approval_id,
                decision=ApprovalDecision.APPROVE,
            )
        )
        subscription = events_only(
            (await log.subscribe(thread.id, after_sequence=event.sequence)).items
        )
        async with asyncio.timeout(5):
            while True:
                event = await anext(subscription)
                if is_turn_closing(event.payload):
                    break
        await subscription.aclose()
        if deleted:
            assert isinstance(event.payload, TurnFailed)
            assert event.payload.code is ErrorCode.NOT_FOUND
            assert len(model.messages) == 1
        else:
            assert isinstance(event.payload, TurnCompleted)
            assert event.payload.outcome is CompletionOutcome.WORK
            assert len(model.messages) == 2
            assert model.messages[1][1].content == original_message
            assert any(
                "mode.read-only.write" in str(message.content) for message in model.messages[1]
            )
        calls = [
            event.payload
            for event in log.thread_events(thread.id)
            if isinstance(event.payload, ToolCall)
        ]
        assert [call.name for call in calls] == ["fetch", "remember"]

    asyncio.run(scenario())


class EmptyRoutineModel(RoutineModel):
    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        self.messages.append(list(messages))
        yield AIMessageChunk(content="")


def test_empty_zero_token_model_response_is_work(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    routine_file(instance, "description: News")
    model = EmptyRoutineModel()
    events = asyncio.run(fire(instance, model))
    assert len(model.messages) == 1
    completed = events[-1].payload
    assert isinstance(completed, TurnCompleted)
    assert completed.total == 0
    assert completed.outcome is CompletionOutcome.WORK
    assert turn_metrics(events, {}).records[0].cost is None


@pytest.mark.parametrize("field, value", [("steps", "1"), ("seconds", "0.001")])
def test_routine_limits_apply_to_model_execution(tmp_path: Path, field: str, value: str) -> None:
    class SlowModel(RoutineModel):
        async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
            await asyncio.sleep(0.05)
            yield AIMessageChunk(content="Done")

    instance = instance_at(tmp_path)
    routine_file(instance, f"description: News\n{field}: {value}")
    events = asyncio.run(fire(instance, SlowModel()))
    failed = events[-1].payload
    assert isinstance(failed, TurnFailed)
    assert failed.code is ErrorCode.BUDGET_EXCEEDED
    assert field in failed.message


@pytest.mark.parametrize("unpriced", [False, True])
def test_daily_budget_refuses_routine_before_code_execution(tmp_path: Path, unpriced: bool) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        path = routine_file(instance, "description: News")
        (path.parent / "run.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def fetch() -> None:
    """Fetch news."""
    raise AssertionError("Code must not run")
''')
        manifest = tmp_path / "kinby.toml"
        contents = manifest.read_text()
        if unpriced:
            contents = contents.replace("openai:gpt-5", "custom:main")
        manifest.write_text(contents + "[budgets]\nusd_per_day = 0.001\n")
        log = EventLog(instance.manifest.state_dir)
        if not unpriced:
            thread_id, turn_id = uuid4(), uuid4()
            await log.append(
                thread_id, turn_id, TurnStarted(message="Earlier work", model="openai:gpt-5")
            )
            await log.append(
                thread_id, turn_id, TurnCompleted(input_tokens=1_000_000, output_tokens=0)
            )
        before = every_event(log)
        model = RoutineModel()
        with pytest.raises(ModelUnpriced if unpriced else BudgetExceeded):
            await fire(instance, model)
        assert every_event(log) == before
        assert model.messages == []

    asyncio.run(scenario())


def test_missing_shared_code_step_fails_as_not_found(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    routine_file(instance, "description: News\nrun: missing")
    model = RoutineModel()
    events = asyncio.run(fire(instance, model))
    assert model.messages == []
    failed = events[-1].payload
    assert isinstance(failed, TurnFailed)
    assert failed.code is ErrorCode.NOT_FOUND
    assert 'Code step tool "missing"' in failed.message


@pytest.mark.parametrize("signalled", [False, True])
def test_built_in_intake_completion_resets_failure_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signalled: bool
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv(HUB_URL_VARIABLE, "http://hub.test")
        monkeypatch.setenv(HUB_SCOPES_VARIABLE, Scope.LINE_INTAKE.value)
        frontmatter = "description: Intake\nmode: full-access\nrun: run_line_intake"
        if signalled:
            monkeypatch.setenv("SIGNAL_SECRET", "secret")
            frontmatter += "\nsignal:\n  secret: SIGNAL_SECRET"
        instance = instance_at(tmp_path)
        routine_file(instance, frontmatter)
        should_fail = True

        async def fake_call_hub(method: str, payload: dict[str, object], action: str) -> object:
            if should_fail:
                raise RuntimeError("workbench restarting")
            return {"runs": []}

        monkeypatch.setattr(intake, "call_hub", fake_call_hub)
        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model)
        payload = RoutinePayload(body="opened", content_type="text/plain") if signalled else None

        accepted = await dispatcher.scheduler.run(
            RoutineRunCommand(name=RoutineName("news"), payload=payload)
        )
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()
        listed = await dispatcher.scheduler.list(RoutineListCommand())
        assert listed.routines[0].failure_count == 1

        should_fail = False
        accepted = await dispatcher.scheduler.run(
            RoutineRunCommand(name=RoutineName("news"), payload=payload)
        )
        await dispatcher.scheduler.tick()
        await dispatcher.scheduler.drain()

        completed = next(
            event.payload
            for event in log.thread_events(accepted.thread_id)
            if isinstance(event.payload, TurnCompleted)
        )
        assert completed.outcome is CompletionOutcome.NO_WORK
        assert completed.intake is True
        assert model.messages == []
        listed = await dispatcher.scheduler.list(RoutineListCommand())
        assert listed.routines[0].failure_count == 0

    asyncio.run(scenario())


def test_shared_tool_named_run_line_intake_does_not_reset_failure_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.delenv(HUB_URL_VARIABLE, raising=False)
        monkeypatch.delenv(HUB_SCOPES_VARIABLE, raising=False)
        instance = instance_at(tmp_path)
        routine_file(instance, "description: Custom\nrun: run_line_intake")
        marker = tmp_path / "fail-once"
        marker.touch()
        tools = instance.path / "tools"
        tools.mkdir()
        (tools / "run_line_intake.py").write_text(
            f'''from pathlib import Path
from kinby.plugins import tool
@tool(write=False)
def run_line_intake() -> None:
    """Ordinary shared tool with the same name."""
    marker = Path({str(marker)!r})
    if marker.exists():
        marker.unlink()
        raise RuntimeError("transient error")
    return None
'''
        )
        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model)

        await dispatcher.scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await dispatcher.scheduler.drain()
        assert (await dispatcher.scheduler.list(RoutineListCommand())).routines[
            0
        ].failure_count == 1

        accepted = await dispatcher.scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await dispatcher.scheduler.drain()

        completed = next(
            event.payload
            for event in log.thread_events(accepted.thread_id)
            if isinstance(event.payload, TurnCompleted)
        )
        assert completed.outcome is CompletionOutcome.NO_WORK
        assert completed.intake is False
        assert model.messages == []
        assert (await dispatcher.scheduler.list(RoutineListCommand())).routines[
            0
        ].failure_count == 1

    asyncio.run(scenario())


def test_routine_edited_from_intake_before_execution_does_not_reset_failure_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        monkeypatch.setenv(HUB_URL_VARIABLE, "http://hub.test")
        monkeypatch.setenv(HUB_SCOPES_VARIABLE, Scope.LINE_INTAKE.value)
        instance = instance_at(tmp_path)
        routine_path = routine_file(
            instance, "description: Intake\nmode: full-access\nrun: run_line_intake"
        )
        tools = instance.path / "tools"
        tools.mkdir()
        (tools / "ordinary_check.py").write_text(
            '''from kinby.plugins import tool
@tool(write=False)
def ordinary_check() -> None:
    """Ordinary check that finds no work."""
    return None
'''
        )

        async def failing_hub(method: str, payload: dict[str, object], action: str) -> object:
            raise RuntimeError("workbench restarting")

        monkeypatch.setattr(intake, "call_hub", failing_hub)

        rewrite_on_next_before = False

        class RewritingSnapshots(FakeSnapshotStore):
            async def capture(self, ref: SnapshotRef) -> TreeId:
                nonlocal rewrite_on_next_before
                if rewrite_on_next_before and ref.endswith(f"/{SnapshotBoundary.BEFORE.value}"):
                    rewrite_on_next_before = False
                    routine_path.write_text(
                        routine_path.read_text().replace(
                            "run: run_line_intake", "run: ordinary_check"
                        )
                    )
                return await super().capture(ref)

        model = RoutineModel()
        dispatcher, log = signal_runtime(instance, model, snapshots=RewritingSnapshots())

        await dispatcher.scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await dispatcher.scheduler.drain()
        assert (await dispatcher.scheduler.list(RoutineListCommand())).routines[
            0
        ].failure_count == 1

        rewrite_on_next_before = True
        accepted = await dispatcher.scheduler.run(RoutineRunCommand(name=RoutineName("news")))
        await dispatcher.scheduler.drain()

        completed = next(
            event.payload
            for event in log.thread_events(accepted.thread_id)
            if isinstance(event.payload, TurnCompleted)
        )
        assert completed.outcome is CompletionOutcome.NO_WORK
        assert completed.intake is False
        assert model.messages == []
        assert (await dispatcher.scheduler.list(RoutineListCommand())).routines[
            0
        ].failure_count == 1

    asyncio.run(scenario())
