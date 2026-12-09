import asyncio
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest

from kinby.cli import main
from kinby.contracts import (
    AcceptedResult,
    ApiUse,
    ApprovalRequested,
    CompletionOutcome,
    DelegatedRun,
    DelegatedRunOutcome,
    DeliveryId,
    DenyCounts,
    ErrorCode,
    ErrorEnvelope,
    Event,
    FactoryRunOrigin,
    FactoryRunStatus,
    GateDecider,
    GateOutcome,
    MemoryRecalled,
    MemoryRecapped,
    ModelCallMismatch,
    ModelCompleted,
    Navigation,
    NavigationMeans,
    NodeId,
    Origin,
    OriginUse,
    Payload,
    PermissionMode,
    ProfileCounted,
    ProfileVersion,
    RecallWeek,
    RoutineName,
    RoutineOrigin,
    RoutineTrigger,
    RunDelegated,
    RunStop,
    RunStopped,
    RunTokens,
    Scope,
    SourceRuns,
    StatsBucket,
    StatsBucketSize,
    StatsGetResult,
    StatsSummary,
    SubscriptionUse,
    ThreadCompacted,
    ThreadCreateResult,
    ThreadTitled,
    ToolCall,
    ToolGated,
    ToolResult,
    ToolTime,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnMetrics,
    TurnRated,
    TurnStarted,
    TurnVerdict,
    UsageSource,
    UserOrigin,
)
from kinby.core.budgets import DAILY_COST_EVENTS, DailyBudget, check_daily_budget, daily_cost
from kinby.core.dispatcher import Dispatcher, TurnConfig, build_dispatcher
from kinby.core.events import EventLog
from kinby.core.pricing import SHIPPED_PRICES, instance_prices, price_map
from kinby.core.runtime import boot_instance
from kinby.core.turn_metrics import TurnKey, turn_metrics
from kinby.core.turn_runner import LangGraphRunner
from kinby.core.turns import PreparedTurnRequest, TurnContext, TurnOutcome, TurnPreparation
from kinby.instance import Budgets, ModelName, ModelPrice, init_instance, load_instance
from kinby.memory import Episode, Fact, GraphStore, RecappedTurn
from kinby.memory.facade import new_node_id
from tests.helpers import (
    cannot_restore,
    does_not_park,
    every_event,
    fixed_permission_ceiling,
    fixed_turn_preparation,
    historical_event_log,
    no_routines,
    thread_events,
    write_events,
)
from tests.test_routines import RoutineModel, instance_at
from tests.test_scheduler import call


class MetricsRunner:
    async def run(self, turn: PreparedTurnRequest, context: TurnContext) -> TurnOutcome:
        for call_id in ("bash-1", "bash-2"):
            await context.emit(ToolCall(call_id=call_id, name="bash", arguments={}, write=True))
            await context.emit(
                ToolResult(
                    call_id=call_id,
                    name="bash",
                    output="done",
                    error=False,
                    duration_ms=5,
                )
            )
        await context.emit(
            ToolCall(call_id="search-1", name="memory_search", arguments={}, write=False)
        )
        await context.emit(
            ToolResult(
                call_id="search-1",
                name="memory_search",
                output="find",
                error=False,
                duration_ms=2,
            )
        )
        await context.emit(
            ToolCall(call_id="open-1", name="memory_open", arguments={}, write=False)
        )
        await context.emit(
            ToolResult(
                call_id="open-1",
                name="memory_open",
                output="remember",
                error=False,
                duration_ms=2,
            )
        )
        await context.emit(
            ApprovalRequested(
                approval_id=uuid4(),
                name="bash",
                arguments={},
                rule="ask",
            )
        )
        await context.emit(
            ToolGated(
                call_id="deny-policy",
                name="bash",
                action=GateOutcome.DENY,
                rule="bash.deny[0]",
                decided_by=GateDecider.POLICY,
            )
        )
        await context.emit(
            ToolGated(
                call_id="deny-user",
                name="remember",
                action=GateOutcome.DENY,
                rule="mode.ask.write",
                decided_by=GateDecider.USER,
            )
        )
        return TurnOutcome(input_tokens=11, output_tokens=7)

    resume = does_not_park
    restore = cannot_restore
    routine_mode = no_routines


async def _record_metrics_turn(dispatcher: Dispatcher) -> AcceptedResult:
    created = await dispatcher.dispatch("thread.create", {}, {Scope.THREAD_OPERATE})
    assert isinstance(created, ThreadCreateResult)
    accepted = await dispatcher.dispatch(
        "thread.turn.start",
        {"thread_id": created.id, "message": "Measure this turn"},
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(accepted, AcceptedResult)
    subscription = await thread_events(dispatcher, {"thread_id": created.id, "after_sequence": 0})
    events: list[Event] = []
    while True:
        event = await asyncio.wait_for(anext(subscription), timeout=5)
        assert isinstance(event, Event)
        events.append(event)
        if isinstance(event.payload, TurnCompleted):
            break
    await subscription.aclose()
    return accepted


def test_stats_get_reports_one_turn_record_from_the_event_log(tmp_path: Path) -> None:
    async def scenario() -> None:
        event_log = EventLog(tmp_path)
        dispatcher = build_dispatcher(
            tmp_path,
            event_log=event_log,
            turns=TurnConfig(
                fixed_turn_preparation,
                fixed_permission_ceiling,
                MetricsRunner(),
            ),
        )
        accepted = await _record_metrics_turn(dispatcher)
        events = every_event(event_log)
        started = events[0]
        closed = events[-1]

        result = await dispatcher.dispatch("stats.get", {"records": True}, {Scope.INSTANCE_READ})

        assert isinstance(result, StatsGetResult)
        assert result.unpriced_models == []
        assert len(result.records) == 1
        record = result.records[0]
        assert record.thread_id == accepted.thread_id
        assert record.turn_id == accepted.turn_id
        assert record.model == "openai:gpt-5"
        assert record.prompt_version == "123456789abc"
        assert record.closing_kind == "completed"
        assert record.started_at == started.timestamp
        assert record.closed_at == closed.timestamp
        assert record.duration_seconds == (closed.timestamp - started.timestamp).total_seconds()
        assert record.input_tokens == 11
        assert record.output_tokens == 7
        assert record.recap_input_tokens == 0
        assert record.recap_output_tokens == 0
        assert record.cost == 0.00008375
        assert record.tool_calls == {"bash": 2, "memory_search": 1, "memory_open": 1}
        assert record.memory_calls.model_dump() == {
            "search": 1,
            "open": 1,
            "remember": 0,
            "forget": 0,
        }
        assert record.memory_consulted is True
        assert record.approvals_requested == 1
        assert record.denies == DenyCounts(policy=1, user=1)
        assert record.tool_duration == ToolTime(read_ms=4, write_ms=10)
        assert record.memory_measured is False
        assert record.rating is None
        assert result.buckets[0].cost == 0.00008375

    asyncio.run(scenario())


def test_stats_get_uses_a_manifest_price_override(tmp_path: Path) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path, model="openai:gpt-5")
    with (instance_path / "kinby.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('\n[prices."openai:gpt-5"]\ninput = 2\noutput = 4\n')
    instance = load_instance(instance_path)
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="priced", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            TurnCompleted(input_tokens=100, output_tokens=10),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(
            instance.manifest.state_dir,
            event_log=historical_event_log(instance.manifest.state_dir, events),
            prices=partial(instance_prices, instance),
        ).dispatch("stats.get", {"records": True}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].cost == 0.00024
    assert result.buckets[0].cost == 0.00024


def test_a_booted_instance_prices_stats_with_its_current_manifest_prices(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        with (tmp_path / "kinby.toml").open("a", encoding="utf-8") as manifest:
            manifest.write(
                '[memory]\nrecap = "off"\n'
                '[prices."custom:priced"]\ninput = 2\noutput = 4\n'
                '[prices."openai:gpt-5"]\ninput = 2\noutput = 4\n'
            )
        log = EventLog(instance.manifest.state_dir)
        thread_id = uuid4()
        for model in ("custom:priced", "openai:gpt-5"):
            turn_id = uuid4()
            await log.append(thread_id, turn_id, TurnStarted(message="priced", model=model))
            await log.append(thread_id, turn_id, TurnCompleted(input_tokens=100, output_tokens=10))
        runtime = await boot_instance(instance)
        try:
            booted = await call(runtime.dispatcher, "stats.get", records=True)
            read = await call(runtime.dispatcher, "manifest.get")
            await call(
                runtime.dispatcher,
                "manifest.set",
                values=read.values.model_dump(mode="json"),
                prices={"custom:priced": {"input": 4, "output": 8}},
                hash=read.hash,
            )
            repriced = await call(runtime.dispatcher, "stats.get", records=True)
        finally:
            await runtime.stop_after_running_routine()

        assert [record.cost for record in booted.records] == [0.00024, 0.00024]
        assert booted.unpriced_models == []
        assert [record.cost for record in repriced.records] == [0.00048, 0.00024]

    asyncio.run(scenario())


def test_turn_metrics_prices_cached_tokens_at_cache_rates() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    prices = {"openai:gpt-5": ModelPrice(input=1.25, output=10, cache_read=0.125)}
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="cached", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            TurnCompleted(
                input_tokens=1000,
                output_tokens=0,
                cache_read_tokens=800,
            ),
        ),
    ]

    record = turn_metrics(events, prices).records[0]
    input_rate = {"openai:gpt-5": ModelPrice(input=1.25, output=10)}

    assert record.cost == 0.00035
    assert daily_cost(events, prices, now.date()).usd == 0.00035
    assert daily_cost(events, input_rate, now.date()).usd == 0.00125


def test_stats_get_cost_uses_cache_rates(tmp_path: Path) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="cached", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            TurnCompleted(
                input_tokens=1000,
                output_tokens=0,
                cache_read_tokens=800,
            ),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(
            tmp_path,
            event_log=historical_event_log(tmp_path, events),
            prices=lambda: {"openai:gpt-5": ModelPrice(input=1.25, output=10, cache_read=0.125)},
        ).dispatch("stats.get", {"records": True}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].cost == 0.00035
    assert result.buckets[0].cost == 0.00035


def test_stats_warns_when_model_calls_disagree_with_the_closing_total(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="priced", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            ModelCompleted(
                model="openai:gpt-5",
                input_tokens=3,
                output_tokens=2,
                cache_read_tokens=1,
                cache_creation_tokens=2,
                duration_ms=10,
            ),
        ),
        _event(
            3,
            thread_id,
            turn_id,
            now,
            TurnCompleted(
                input_tokens=4,
                output_tokens=2,
                cache_read_tokens=1,
                cache_creation_tokens=2,
            ),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get", {"records": True}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].cost == 0.000023875
    assert result.records[0].cache_read_tokens == 1
    assert result.records[0].cache_creation_tokens == 2
    assert result.buckets[0].cache_read_tokens == 1
    assert result.buckets[0].cache_creation_tokens == 2
    assert result.warnings == [ModelCallMismatch(thread_id=thread_id, turn_id=turn_id)]


def test_stats_does_not_warn_for_no_work_closing_totals(tmp_path: Path) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="no work", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            ModelCompleted(
                model="openai:gpt-5",
                input_tokens=3,
                output_tokens=2,
                duration_ms=10,
            ),
        ),
        _event(
            3,
            thread_id,
            turn_id,
            now,
            TurnCompleted(
                input_tokens=0,
                output_tokens=0,
                outcome=CompletionOutcome.NO_WORK,
            ),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get", {}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.warnings == []


def test_turn_metrics_records_whether_a_completed_turn_did_work() -> None:
    thread_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        *_turn_events(
            thread_id,
            uuid4(),
            started_at,
            TurnStarted(message="check", model="openai:gpt-5"),
            TurnCompleted(input_tokens=0, output_tokens=0, outcome=CompletionOutcome.NO_WORK),
        ),
        *_turn_events(
            thread_id,
            uuid4(),
            started_at,
            TurnStarted(message="do", model="openai:gpt-5"),
            TurnCompleted(input_tokens=3, output_tokens=2),
        ),
    ]

    records = turn_metrics(events).records

    assert [record.outcome for record in records] == ["no-work", "work"]


def test_a_turn_metrics_record_without_an_outcome_reads_as_work() -> None:
    record = turn_metrics(
        _turn_events(
            uuid4(),
            uuid4(),
            datetime(2026, 9, 1, 10, tzinfo=UTC),
            TurnStarted(message="do", model="openai:gpt-5"),
            TurnCompleted(input_tokens=3, output_tokens=2),
        )
    ).records[0]
    stored = record.model_dump(mode="json")
    del stored["outcome"]

    assert TurnMetrics.model_validate(stored).outcome == "work"


def _model_call(input_tokens: int, output_tokens: int) -> ModelCompleted:
    return ModelCompleted(
        model="anthropic:claude-haiku-4-5",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        duration_ms=1,
    )


def _tool_result(name: str, output: str) -> ToolResult:
    return ToolResult(call_id=f"{name}-{len(output)}", name=name, output=output, error=False)


def test_stats_get_measures_memory_tokens_from_model_call_deltas(tmp_path: Path) -> None:
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        *_turn_events(
            uuid4(),
            uuid4(),
            started_at,
            TurnStarted(message="recall", model="anthropic:claude-haiku-4-5"),
            _model_call(1000, 50),
            _tool_result("memory_search", "found"),
            _model_call(1250, 40),
            _tool_result("memory_open", "a" * 30),
            _tool_result("bash", "b" * 10),
            _model_call(1690, 20),
            _tool_result("bash", "done"),
            _model_call(1800, 30),
            TurnCompleted(input_tokens=5740, output_tokens=140),
        ),
        *_turn_events(
            uuid4(),
            uuid4(),
            started_at,
            TurnStarted(message="before model calls", model="anthropic:claude-haiku-4-5"),
            _tool_result("memory_search", "found"),
            TurnCompleted(input_tokens=10, output_tokens=2),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    measured, unmeasured = result.records
    assert measured.memory_tokens == 200 + 300
    assert measured.memory_carried_tokens == 200 * 2 + 300 * 1
    assert measured.memory_carried_cost == pytest.approx(700 * 0.1 / 1_000_000)
    assert measured.memory_measured is True
    assert unmeasured.memory_tokens == 0
    assert unmeasured.memory_measured is False
    assert result.total.memory_tokens == 500
    assert result.total.memory_carried_tokens == 700
    assert result.total.memory_carried_cost == pytest.approx(700 * 0.1 / 1_000_000)
    assert result.total.memory_estimated_turns == 1


def test_stats_get_counts_no_memory_from_a_step_its_input_shrank_across(tmp_path: Path) -> None:
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = _turn_events(
        uuid4(),
        uuid4(),
        started_at,
        TurnStarted(message="reason", model="anthropic:claude-haiku-4-5"),
        _model_call(1000, 500),
        _tool_result("memory_search", "found"),
        _model_call(1200, 40),
        _model_call(1300, 20),
        TurnCompleted(input_tokens=3500, output_tokens=560),
    )

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    record = result.records[0]
    assert record.memory_tokens == 0
    assert record.memory_carried_tokens == 0
    assert record.memory_carried_cost == 0
    assert record.memory_measured is False


class ProfileTokenizer:
    def __init__(self) -> None:
        self.counted: list[tuple[ModelName, str]] = []

    def __call__(self, model: ModelName, text: str) -> int:
        self.counted.append((model, text))
        return len(text)


def test_stats_get_adds_each_turns_profile_size_counted_once_per_profile_version(
    tmp_path: Path,
) -> None:
    async def scenario() -> list[TurnMetrics]:
        instance = instance_at(tmp_path)
        profile = instance.path / "memory" / "profile.md"
        profile.parent.mkdir()
        log = EventLog(instance.manifest.state_dir)
        runner = LangGraphRunner(
            instance, event_log=log, model_factory=lambda _: RoutineModel(), tokenizer=tokenizer
        )
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            event_log=log,
            turns=TurnConfig(runner.prepare_for_turn, runner.permission_ceiling, runner),
        )
        for text in ("Prefers tea.", "Prefers tea.", "Prefers green tea."):
            profile.write_text(text, encoding="utf-8")
            await _record_metrics_turn(dispatcher)
        result = await dispatcher.dispatch("stats.get", {"records": True}, {Scope.INSTANCE_READ})
        assert isinstance(result, StatsGetResult)
        return result.records

    tokenizer = ProfileTokenizer()

    first, second, edited = asyncio.run(scenario())

    assert tokenizer.counted == [
        ("openai:gpt-5", "Prefers tea."),
        ("openai:gpt-5", "Prefers green tea."),
    ]
    assert first.profile_version is not None
    assert second.profile_version == first.profile_version
    assert edited.profile_version not in (None, first.profile_version)
    assert [first.memory_tokens, second.memory_tokens, edited.memory_tokens] == [12, 12, 18]
    assert all(record.memory_measured for record in (first, second, edited))


def _profile_runner(tmp_path: Path, tokenizer: ProfileTokenizer) -> tuple[LangGraphRunner, Path]:
    instance = instance_at(tmp_path)
    profile = instance.path / "memory" / "profile.md"
    profile.parent.mkdir()
    profile.write_text("Prefers tea.", encoding="utf-8")
    runner = LangGraphRunner(
        instance,
        event_log=EventLog(instance.manifest.state_dir),
        model_factory=lambda _: RoutineModel(),
        tokenizer=tokenizer,
    )
    return runner, profile


async def _run_prepared(
    runner: LangGraphRunner, preparation: TurnPreparation, emitted: list[Payload]
) -> None:
    async def emit(payload: Payload) -> Event:
        emitted.append(payload)
        return Event(
            sequence=len(emitted),
            thread_id=uuid4(),
            turn_id=uuid4(),
            payload=payload,
            timestamp=datetime.now(UTC),
        )

    await runner.run(
        PreparedTurnRequest(
            thread_id=uuid4(),
            turn_id=uuid4(),
            message="Hello",
            model=preparation.model,
            permission_mode=PermissionMode.ASK,
            system_prompt=preparation.system_prompt,
        ),
        TurnContext(Budgets(), emit),
    )


def _counted(emitted: list[Payload]) -> list[ProfileCounted]:
    return [payload for payload in emitted if isinstance(payload, ProfileCounted)]


def test_a_turn_counts_the_profile_it_was_prepared_with_after_the_file_changes(
    tmp_path: Path,
) -> None:
    tokenizer = ProfileTokenizer()
    runner, profile = _profile_runner(tmp_path, tokenizer)
    emitted: list[Payload] = []

    preparation = runner.prepare_for_turn()
    profile.write_text("Prefers coffee.", encoding="utf-8")
    asyncio.run(_run_prepared(runner, preparation, emitted))

    assert tokenizer.counted == [("openai:gpt-5", "Prefers tea.")]
    assert [(counted.version, counted.tokens) for counted in _counted(emitted)] == [
        (preparation.profile_version, 12)
    ]


def test_turns_that_start_together_count_a_new_profile_version_once(tmp_path: Path) -> None:
    tokenizer = ProfileTokenizer()
    runner, _ = _profile_runner(tmp_path, tokenizer)
    emitted: list[Payload] = []

    async def scenario() -> None:
        first = runner.prepare_for_turn()
        second = runner.prepare_for_turn()
        await asyncio.gather(
            _run_prepared(runner, first, emitted), _run_prepared(runner, second, emitted)
        )

    asyncio.run(scenario())

    assert tokenizer.counted == [("openai:gpt-5", "Prefers tea.")]
    assert len(_counted(emitted)) == 1


def test_a_turn_whose_profile_version_was_never_counted_reads_as_estimated() -> None:
    record = turn_metrics(
        _turn_events(
            uuid4(),
            uuid4(),
            datetime(2026, 9, 1, 10, tzinfo=UTC),
            TurnStarted(message="do", model="openai:gpt-5", profile_version=ProfileVersion("abc")),
            _model_call(3, 2),
            TurnCompleted(input_tokens=3, output_tokens=2),
        )
    ).records[0]

    assert record.memory_tokens == 0
    assert record.memory_measured is False


def test_stats_get_lists_the_nodes_each_turn_recalled(tmp_path: Path) -> None:
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    fact = NodeId("2026-09-02-deploys-run-from-the-hub")
    episode = NodeId("2026-08-30-fixed-the-deployment")
    events = [
        *_turn_events(
            uuid4(),
            uuid4(),
            started_at,
            TurnStarted(message="recall", model="openai:gpt-5"),
            MemoryRecalled(nodes=(fact, episode)),
            MemoryRecalled(nodes=(fact,)),
            TurnCompleted(input_tokens=10, output_tokens=2),
        ),
        *_turn_events(
            uuid4(),
            uuid4(),
            started_at,
            TurnStarted(message="no recall", model="openai:gpt-5"),
            TurnCompleted(input_tokens=10, output_tokens=2),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert [record.recalled for record in result.records] == [[fact, episode], []]


def test_a_turn_metrics_record_from_a_core_that_estimated_memory_reads_as_estimated() -> None:
    record = turn_metrics(
        _turn_events(
            uuid4(),
            uuid4(),
            datetime(2026, 9, 1, 10, tzinfo=UTC),
            TurnStarted(message="do", model="openai:gpt-5"),
            _model_call(3, 2),
            TurnCompleted(input_tokens=3, output_tokens=2),
        )
    ).records[0]
    stored = record.model_dump(mode="json")
    del stored["memory_measured"]

    assert record.memory_measured is True
    assert TurnMetrics.model_validate(stored).memory_measured is False


def test_stats_warning_eligibility_is_scoped_to_each_turn(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    legacy_id = uuid4()
    missing_call_id = uuid4()
    recorded_call_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            legacy_id,
            now,
            TurnStarted(message="legacy", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            legacy_id,
            now,
            TurnCompleted(input_tokens=4, output_tokens=2),
        ),
        _event(
            3,
            thread_id,
            recorded_call_id,
            now,
            TurnStarted(message="recorded", model="openai:gpt-5"),
        ),
        _event(
            4,
            thread_id,
            recorded_call_id,
            now,
            ModelCompleted(
                model="openai:gpt-5",
                input_tokens=3,
                output_tokens=1,
                duration_ms=10,
            ),
        ),
        _event(
            5,
            thread_id,
            recorded_call_id,
            now,
            TurnCompleted(input_tokens=3, output_tokens=1),
        ),
        _event(
            6,
            thread_id,
            missing_call_id,
            now,
            TurnStarted(message="missing", model="openai:gpt-5"),
        ),
        _event(
            7,
            thread_id,
            missing_call_id,
            now,
            TurnCompleted(input_tokens=4, output_tokens=2),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get", {}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.warnings == []


def test_stats_and_daily_budget_count_failed_turn_tokens(tmp_path: Path) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="failed", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            TurnFailed(
                code=ErrorCode.INTERNAL,
                message="failed",
                input_tokens=4,
                output_tokens=2,
            ),
        ),
    ]
    log = historical_event_log(tmp_path, events)

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=log).dispatch(
            "stats.get", {"records": True}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].closing_kind == "failed"
    assert result.records[0].input_tokens == 4
    assert result.records[0].output_tokens == 2
    assert result.records[0].cost == 0.000025
    assert daily_cost(every_event(log), price_map(), now.date()).usd == 0.000025


def test_stats_get_reports_unpriced_models_and_sums_only_priced_turns(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    priced_id = uuid4()
    unpriced_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            priced_id,
            now,
            TurnStarted(message="priced", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            priced_id,
            now,
            TurnCompleted(input_tokens=100, output_tokens=10),
        ),
        _event(
            3,
            thread_id,
            unpriced_id,
            now,
            TurnStarted(message="unknown", model="other:model"),
        ),
        _event(
            4,
            thread_id,
            unpriced_id,
            now,
            TurnCompleted(input_tokens=100, output_tokens=10),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert [record.cost for record in result.records] == [0.000225, None]
    assert result.unpriced_models == ["other:model"]
    assert result.buckets[0].cost == 0.000225


def test_stats_get_prices_recap_tokens_at_their_model_and_keeps_old_markers_unknown(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    priced_id = uuid4()
    legacy_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            priced_id,
            now,
            TurnStarted(message="new marker", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            priced_id,
            now,
            TurnCompleted(input_tokens=100, output_tokens=10),
        ),
        _event(
            3,
            thread_id,
            priced_id,
            now,
            MemoryRecapped(
                node=None,
                input_tokens=50,
                output_tokens=5,
                model="anthropic:claude-sonnet-4-6",
            ),
        ),
        _event(
            4,
            thread_id,
            legacy_id,
            now,
            TurnStarted(message="old marker", model="openai:gpt-5"),
        ),
        _event(
            5,
            thread_id,
            legacy_id,
            now,
            TurnCompleted(input_tokens=100, output_tokens=10),
        ),
        _event(
            6,
            thread_id,
            legacy_id,
            now,
            MemoryRecapped(node=None, input_tokens=50, output_tokens=5),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].cost == 0.00045
    assert result.records[1].cost is None
    assert result.records[1].prompt_version is None
    assert result.buckets[0].cost == 0.00045


def test_stats_get_adds_compactions_to_their_turn_apart_and_prices_them_at_their_model(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    priced_id = uuid4()
    unpriced_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)

    def compacted(model: str) -> ThreadCompacted:
        return ThreadCompacted(
            summary="Summary.", boundary=2, input_tokens=200, output_tokens=20, model=model
        )

    events = [
        _event(1, thread_id, priced_id, now, TurnStarted(message="go", model="openai:gpt-5")),
        _event(2, thread_id, priced_id, now, TurnCompleted(input_tokens=100, output_tokens=10)),
        _event(3, thread_id, priced_id, now, compacted("openai:gpt-5")),
        _event(
            4,
            thread_id,
            priced_id,
            now,
            MemoryRecapped(
                node=None, input_tokens=50, output_tokens=5, model="anthropic:claude-sonnet-4-6"
            ),
        ),
        _event(5, thread_id, priced_id, now, compacted("openai:gpt-5")),
        _event(6, thread_id, unpriced_id, now, TurnStarted(message="go", model="openai:gpt-5")),
        _event(7, thread_id, unpriced_id, now, TurnCompleted(input_tokens=100, output_tokens=10)),
        _event(8, thread_id, unpriced_id, now, compacted("other:model")),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    priced, unpriced = result.records
    assert (priced.input_tokens, priced.output_tokens) == (550, 55)
    assert (priced.compaction_input_tokens, priced.compaction_output_tokens) == (400, 40)
    assert (priced.recap_input_tokens, priced.recap_output_tokens) == (50, 5)
    assert priced.cost == pytest.approx(0.000225 + 2 * 0.00045 + 0.000225)
    assert unpriced.cost is None
    assert result.unpriced_models == ["other:model"]


def test_stats_and_daily_cost_count_a_threads_title_as_recap_tokens_at_its_model(
    tmp_path: Path,
) -> None:
    early_thread, early_turn = uuid4(), uuid4()
    late_thread, late_turn = uuid4(), uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    titled = ThreadTitled(
        title="Launch plan",
        model="anthropic:claude-sonnet-4-6",
        input_tokens=50,
        output_tokens=5,
    )
    events = [
        _event(1, early_thread, early_turn, now, TurnStarted(message="go", model="openai:gpt-5")),
        _event(2, early_thread, early_turn, now, titled),
        _event(3, early_thread, early_turn, now, TurnCompleted(input_tokens=100, output_tokens=10)),
        _event(4, late_thread, late_turn, now, TurnStarted(message="go", model="openai:gpt-5")),
        _event(5, late_thread, late_turn, now, TurnCompleted(input_tokens=100, output_tokens=10)),
        _event(6, late_thread, late_turn, now, titled),
    ]
    event_log = historical_event_log(tmp_path, events)

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=event_log).dispatch(
            "stats.get", {"records": True}, {Scope.INSTANCE_READ}
        )
    )
    spent = daily_cost(event_log.events_of(DAILY_COST_EVENTS), SHIPPED_PRICES, now.date())

    assert isinstance(result, StatsGetResult)
    for record in result.records:
        assert (record.input_tokens, record.output_tokens) == (150, 15)
        assert (record.recap_input_tokens, record.recap_output_tokens) == (50, 5)
        assert record.cost == pytest.approx(0.000225 + 0.000225)
    assert spent.usd == pytest.approx(2 * (0.000225 + 0.000225))


def test_stats_get_joins_a_factory_runs_turns_delegated_runs_and_recap_on_its_run_id(
    tmp_path: Path,
) -> None:
    run_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    step_turn = _turn_events(
        uuid4(),
        uuid4(),
        now,
        TurnStarted(
            message="review",
            model="openai:gpt-5",
            origin=FactoryRunOrigin(factory="checks", run_id=run_id, step="review"),
        ),
        TurnCompleted(input_tokens=100, output_tokens=10),
    )
    coded = DelegatedRun(
        usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
        client="claude",
        models=["claude-opus-4-1"],
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=800,
        duration_ms=60_000,
        client_turns=3,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    stop = RunStop(
        run_id=run_id,
        factory="checks",
        work_item={"issue": 7},
        status=FactoryRunStatus.DONE,
        generation=1,
        attempts=[],
    )
    recap = uuid5(run_id, "1")
    events = [
        *step_turn,
        _event(3, run_id, uuid4(), now, RunDelegated(run=coded, step="implement", attempt=1)),
        _event(4, run_id, uuid4(), now, RunStopped(stop=stop)),
        _event(
            5,
            run_id,
            recap,
            now,
            MemoryRecapped(
                node=None,
                input_tokens=50,
                output_tokens=5,
                model="anthropic:claude-sonnet-4-6",
            ),
        ),
        *_turn_events(
            uuid4(),
            uuid4(),
            now,
            TurnStarted(message="chat", model="openai:gpt-5"),
            TurnCompleted(input_tokens=1, output_tokens=1),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.runs == [
        RunTokens(
            run_id=run_id,
            api=ApiUse(input_tokens=150, output_tokens=15, cost=0.00045),
            subscriptions=[
                SubscriptionUse(
                    usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                    runs=1,
                    input_tokens=1000,
                    output_tokens=200,
                    cache_read_tokens=800,
                    duration_ms=60_000,
                ),
                SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
                SubscriptionUse(usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION),
            ],
        )
    ]


def test_stats_get_marks_a_run_that_recalled_a_fact_in_a_step_turn_or_a_coding_session(
    tmp_path: Path,
) -> None:
    graph = GraphStore(tmp_path)
    day = date(2026, 8, 30)
    fact, forgotten = (
        graph.remember(
            Fact(
                node=new_node_id(day, description),
                date=day,
                description=description,
                subjects=("deploys",),
                body=f"{description}.",
                thread=None,
            )
        )
        for description in ("Deploys run from the hub", "Deploys run from a laptop")
    )
    graph.forget(forgotten, day)
    episode = graph.remember(
        Episode(
            node=new_node_id(day, "Fixed the deployment"),
            date=day,
            description="Fixed the deployment",
            subjects=("deploys",),
            body="Fixed the deployment.",
            recaps=RecappedTurn(uuid4(), uuid4()),
            tools=(),
        )
    )
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    in_turn, in_session, episode_only = uuid4(), uuid4(), uuid4()

    def step_turn(run_id: UUID, *recalls: MemoryRecalled) -> list[Event]:
        return _turn_events(
            uuid4(),
            uuid4(),
            now,
            TurnStarted(
                message="implement",
                model="openai:gpt-5",
                origin=FactoryRunOrigin(factory="software", run_id=run_id, step="review"),
            ),
            *recalls,
            TurnCompleted(input_tokens=10, output_tokens=1),
        )

    def session_recall(run_id: UUID, node: NodeId) -> list[Event]:
        coded = DelegatedRun(
            usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
            client="claude",
            models=["claude-opus-4-1"],
            input_tokens=100,
            output_tokens=10,
            duration_ms=1000,
            client_turns=1,
            outcome=DelegatedRunOutcome.COMPLETED,
        )
        return [
            _event(1, run_id, uuid4(), now, RunDelegated(run=coded, step="implement", attempt=1)),
            _event(
                2,
                run_id,
                uuid4(),
                now,
                MemoryRecalled(nodes=(node,), step="implement", attempt=1),
            ),
        ]

    events = [
        *step_turn(in_turn, MemoryRecalled(nodes=(episode, fact))),
        *step_turn(in_session),
        *session_recall(in_session, forgotten),
        *step_turn(episode_only, MemoryRecalled(nodes=(episode,))),
        *session_recall(episode_only, episode),
    ]

    result = asyncio.run(
        build_dispatcher(
            tmp_path, event_log=historical_event_log(tmp_path, events), facts=graph.fact_ids
        ).dispatch("stats.get", {}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert {run.run_id: run.recalled_fact for run in result.runs or []} == {
        in_turn: True,
        in_session: True,
        episode_only: False,
    }


def test_stats_get_marks_a_run_whose_only_record_here_is_a_steps_recall(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    fact = _learned(graph, date(2026, 8, 30), "Deploys run from the hub")
    run_id = uuid4()
    recalled = MemoryRecalled(nodes=(fact,), step="implement", attempt=1)
    events = [_event(1, run_id, uuid4(), datetime(2026, 9, 1, 10, tzinfo=UTC), recalled)]

    result = asyncio.run(
        build_dispatcher(
            tmp_path, event_log=historical_event_log(tmp_path, events), facts=graph.fact_ids
        ).dispatch("stats.get", {}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert [(run.run_id, run.recalled_fact) for run in result.runs or []] == [(run_id, True)]


def _learned(graph: GraphStore, day: date, description: str) -> NodeId:
    return graph.remember(
        Fact(
            node=new_node_id(day, description),
            date=day,
            description=description,
            subjects=("deploys",),
            body=f"{description}.",
            thread=None,
        )
    )


def _worked(at: datetime, origin: Origin, *recalled: NodeId) -> list[Event]:
    return _turn_events(
        uuid4(),
        uuid4(),
        at,
        TurnStarted(message="work", model="openai:gpt-5", origin=origin),
        *(MemoryRecalled(nodes=(node,)) for node in recalled),
        TurnCompleted(input_tokens=10, output_tokens=1),
    )


def _client_step(at: datetime, run_id: UUID, *recalled: NodeId) -> list[Event]:
    coded = DelegatedRun(
        usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
        client="claude",
        models=["claude-opus-4-1"],
        input_tokens=100,
        output_tokens=10,
        duration_ms=1000,
        client_turns=1,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    return [
        _event(1, run_id, uuid4(), at, RunDelegated(run=coded, step="implement", attempt=1)),
        *(
            _event(2, run_id, uuid4(), at, MemoryRecalled(nodes=(node,), step="implement"))
            for node in recalled
        ),
    ]


def test_stats_get_counts_the_work_that_recalled_a_fact_and_the_facts_no_work_recalled(
    tmp_path: Path,
) -> None:
    graph = GraphStore(tmp_path)
    lesson = _learned(graph, date(2026, 8, 1), "Deploys run from the hub")
    dreamt = _learned(graph, date(2026, 8, 2), "Deploys need a tag")
    unread = _learned(graph, date(2026, 8, 3), "Deploys page the user")
    forgotten = _learned(graph, date(2026, 8, 4), "Deploys run from a laptop")
    graph.forget(forgotten, date(2026, 8, 5))
    at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    routine = RoutineOrigin(name=RoutineName("triage"), trigger=RoutineTrigger.SCHEDULED)
    stage = routine.model_copy(
        update={"name": RoutineName("consolidation"), "dreaming_stage": True}
    )
    step, coded = uuid4(), uuid4()
    events = [
        *_worked(at, UserOrigin()),
        *_worked(at, routine, lesson),
        *_worked(at, stage, dreamt, forgotten),
        *_worked(at, FactoryRunOrigin(factory="software", run_id=step, step="review")),
        *_client_step(at, step, lesson),
        *_client_step(at, coded),
    ]

    result = asyncio.run(
        build_dispatcher(
            tmp_path,
            event_log=historical_event_log(tmp_path, events),
            facts=graph.fact_ids,
            live_facts=graph.live_facts,
        ).dispatch("stats.get", {}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert result.recall is not None
    assert (result.recall.work, result.recall.recalled) == (4, 2)
    assert result.recall.facts == 3
    assert [fact.node for fact in result.recall.never_recalled] == [unread, dreamt]
    assert (result.recall.turns, result.recall.turns_recalled) == (2, 1)


def test_stats_get_counts_no_standing_fact_in_the_prompt_as_a_turns_recall(
    tmp_path: Path,
) -> None:
    graph = GraphStore(tmp_path)
    _learned(graph, date(2026, 8, 1), "Invoices go out as PDF")
    at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    standing = TurnStarted(
        message="send the invoice", model="openai:gpt-5", profile_version=ProfileVersion("abc")
    )
    events = _turn_events(
        uuid4(), uuid4(), at, standing, TurnCompleted(input_tokens=10, output_tokens=1)
    )

    result = asyncio.run(
        build_dispatcher(
            tmp_path,
            event_log=historical_event_log(tmp_path, events),
            facts=graph.fact_ids,
            live_facts=graph.live_facts,
        ).dispatch(
            "stats.get",
            {"since": (at - timedelta(hours=24)).isoformat()},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.recall is not None
    assert (result.recall.turns, result.recall.turns_recalled, result.recall.facts) == (1, 0, 1)


def test_stats_get_counts_recall_week_by_week_against_every_earlier_recall(
    tmp_path: Path,
) -> None:
    graph = GraphStore(tmp_path)
    older = _learned(graph, date(2026, 8, 1), "Deploys run from the hub")
    old = _learned(graph, date(2026, 8, 20), "Deploys need a tag")
    new = _learned(graph, date(2026, 9, 2), "Deploys page the user")
    events = [
        *_worked(datetime(2026, 8, 10, tzinfo=UTC), UserOrigin(), older),
        *_worked(datetime(2026, 8, 25, tzinfo=UTC), UserOrigin()),
        *_worked(datetime(2026, 9, 1, tzinfo=UTC), UserOrigin(), old),
        *_worked(datetime(2026, 9, 8, tzinfo=UTC), UserOrigin()),
    ]

    result = asyncio.run(
        build_dispatcher(
            tmp_path,
            event_log=historical_event_log(tmp_path, events),
            facts=graph.fact_ids,
            live_facts=graph.live_facts,
            clock=lambda: datetime(2026, 9, 9, 12, tzinfo=UTC),
        ).dispatch("stats.get", {"since": "2026-08-24T00:00:00Z"}, {Scope.INSTANCE_READ})
    )

    assert isinstance(result, StatsGetResult)
    assert result.recall is not None
    assert (result.recall.work, result.recall.recalled, result.recall.facts) == (3, 1, 3)
    assert [fact.node for fact in result.recall.never_recalled] == [new]
    assert result.recall.weeks == [
        RecallWeek(start=date(2026, 8, 24), work=1, recalled=0, facts=2, never_recalled=1),
        RecallWeek(start=date(2026, 8, 31), work=1, recalled=1, facts=3, never_recalled=1),
        RecallWeek(start=date(2026, 9, 7), work=1, recalled=0, facts=3, never_recalled=1),
    ]


def test_stats_get_counts_no_recall_after_the_range_ends(tmp_path: Path) -> None:
    graph = GraphStore(tmp_path)
    late = _learned(graph, date(2026, 8, 1), "Deploys run from the hub")
    on_time = _learned(graph, date(2026, 8, 2), "Deploys need a tag")
    started = datetime(2026, 9, 1, 10, tzinfo=UTC)
    until = datetime(2026, 9, 2, 10, tzinfo=UTC)

    def turn(recalled: NodeId, at: datetime) -> list[Event]:
        thread_id, turn_id = uuid4(), uuid4()
        return [
            _event(
                1, thread_id, turn_id, started, TurnStarted(message="work", model="openai:gpt-5")
            ),
            _event(2, thread_id, turn_id, at, MemoryRecalled(nodes=(recalled,))),
            _event(3, thread_id, turn_id, at, TurnCompleted(input_tokens=10, output_tokens=1)),
        ]

    events = sorted(
        [*turn(on_time, until), *turn(late, until + timedelta(days=1))],
        key=lambda event: event.timestamp,
    )

    result = asyncio.run(
        build_dispatcher(
            tmp_path,
            event_log=historical_event_log(tmp_path, events),
            facts=graph.fact_ids,
            live_facts=graph.live_facts,
            clock=lambda: datetime(2026, 9, 9, 12, tzinfo=UTC),
        ).dispatch(
            "stats.get",
            {"since": started.isoformat(), "until": until.isoformat()},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.recall is not None
    assert (result.recall.work, result.recall.recalled) == (2, 1)
    assert [fact.node for fact in result.recall.never_recalled] == [late]
    assert result.recall.weeks == [
        RecallWeek(start=date(2026, 8, 31), work=2, recalled=1, facts=2, never_recalled=1)
    ]


def test_turn_metrics_prices_main_tokens_from_the_closing_totals_after_two_recaps() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            now,
            TurnStarted(message="recapped twice", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            now,
            TurnCompleted(
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=80,
            ),
        ),
        _event(
            3,
            thread_id,
            turn_id,
            now,
            MemoryRecapped(
                node=None,
                model="anthropic:claude-sonnet-4-6",
                input_tokens=50,
                output_tokens=5,
                cache_read_tokens=40,
                cache_creation_tokens=5,
            ),
        ),
        _event(
            4,
            thread_id,
            turn_id,
            now,
            MemoryRecapped(
                node=None,
                model="anthropic:claude-sonnet-4-6",
                input_tokens=60,
                output_tokens=6,
                cache_read_tokens=50,
                cache_creation_tokens=5,
            ),
        ),
    ]

    record = turn_metrics(events).records[0]

    assert record.input_tokens == 160
    assert record.output_tokens == 16
    assert record.cache_read_tokens == 130
    assert record.cache_creation_tokens == 5
    assert record.cost == 0.00027375


def test_a_recap_that_spent_no_tokens_needs_no_price() -> None:
    thread_id = uuid4()
    empty_id = uuid4()
    spent_id = uuid4()
    cached_id = uuid4()
    now = datetime(2026, 9, 1, 10, tzinfo=UTC)
    trace_only = _turn_events(
        thread_id,
        empty_id,
        now,
        TurnStarted(message="trace only", model="openai:gpt-5"),
        TurnCompleted(input_tokens=100, output_tokens=10),
        MemoryRecapped(node=None, input_tokens=0, output_tokens=0, model="custom:unpriced"),
    )
    recapped = _turn_events(
        thread_id,
        spent_id,
        now,
        TurnStarted(message="recapped", model="openai:gpt-5"),
        TurnCompleted(input_tokens=100, output_tokens=10),
        MemoryRecapped(node=None, input_tokens=50, output_tokens=5, model="custom:unpriced"),
    )
    cached = _turn_events(
        thread_id,
        cached_id,
        now,
        TurnStarted(message="cached", model="openai:gpt-5"),
        TurnCompleted(input_tokens=100, output_tokens=10),
        MemoryRecapped(
            node=None,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=50,
            model="custom:unpriced",
        ),
    )

    metrics = turn_metrics([*trace_only, *recapped, *cached])

    assert [record.cost for record in metrics.records] == [0.000225, None, None]
    assert metrics.unpriced_models_by_turn == {
        TurnKey(thread_id, spent_id): frozenset({"custom:unpriced"}),
        TurnKey(thread_id, cached_id): frozenset({"custom:unpriced"}),
    }
    check_daily_budget(DailyBudget(limit=1, cost=daily_cost(trace_only, price_map(), now.date())))


def test_turn_metrics_reports_denies_and_read_write_tool_time() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            started_at,
            TurnStarted(message="measure tools", model="openai:gpt-5"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            started_at,
            ToolCall(call_id="read-1", name="read", arguments={}, write=False),
        ),
        _event(
            3,
            thread_id,
            turn_id,
            started_at,
            ToolGated(
                call_id="read-1",
                name="read",
                action=GateOutcome.ALLOW,
                rule="mode.ask.read",
                decided_by=GateDecider.POLICY,
            ),
        ),
        _event(
            4,
            thread_id,
            turn_id,
            started_at,
            ToolResult(
                call_id="read-1",
                name="read",
                output="contents",
                error=False,
                duration_ms=7,
            ),
        ),
        _event(
            5,
            thread_id,
            turn_id,
            started_at,
            ToolCall(call_id="write-1", name="edit", arguments={}, write=True),
        ),
        _event(
            6,
            thread_id,
            turn_id,
            started_at,
            ToolGated(
                call_id="write-1",
                name="edit",
                action=GateOutcome.ALLOW,
                rule="mode.full-access.write",
                decided_by=GateDecider.POLICY,
            ),
        ),
        _event(
            7,
            thread_id,
            turn_id,
            started_at,
            ToolResult(
                call_id="write-1",
                name="edit",
                output="edited",
                error=False,
                duration_ms=11,
            ),
        ),
        _event(
            8,
            thread_id,
            turn_id,
            started_at,
            ToolGated(
                call_id="deny-1",
                name="bash",
                action=GateOutcome.DENY,
                rule="bash.deny[0]",
                decided_by=GateDecider.POLICY,
            ),
        ),
        _event(
            9,
            thread_id,
            turn_id,
            started_at,
            ToolGated(
                call_id="deny-2",
                name="remember",
                action=GateOutcome.DENY,
                rule="mode.ask.write",
                decided_by=GateDecider.USER,
            ),
        ),
        _event(
            10,
            thread_id,
            turn_id,
            started_at,
            ToolCall(call_id="legacy", name="old", arguments={}),
        ),
        _event(
            11,
            thread_id,
            turn_id,
            started_at,
            ToolResult(call_id="legacy", name="old", output="old", error=False),
        ),
        _event(
            12,
            thread_id,
            turn_id,
            started_at + timedelta(seconds=1),
            TurnCompleted(input_tokens=1, output_tokens=1),
        ),
    ]

    record = turn_metrics(events).records[0]

    assert record.denies == DenyCounts(policy=1, user=1)
    assert record.tool_duration == ToolTime(read_ms=7, write_ms=11)


def test_turn_metrics_counts_reads_after_a_write_and_tokens_before_it() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = _turn_events(
        thread_id,
        turn_id,
        started_at,
        TurnStarted(message="navigate then edit", model="openai:gpt-5"),
        ModelCompleted(model="openai:gpt-5", input_tokens=10, output_tokens=5, duration_ms=40),
        ToolCall(call_id="r1", name="read", arguments={"path": "a.py"}, write=False),
        ToolResult(call_id="r1", name="read", output="a", error=False, duration_ms=4),
        ToolCall(call_id="r2", name="read", arguments={"path": "b.py"}, write=False),
        ToolResult(call_id="r2", name="read", output="b", error=False, duration_ms=6),
        ToolCall(call_id="r3", name="read", arguments={"path": "c.py"}, write=False),
        ToolResult(call_id="r3", name="read", output="c", error=False, duration_ms=8),
        ModelCompleted(model="openai:gpt-5", input_tokens=20, output_tokens=10, duration_ms=50),
        ToolCall(call_id="w1", name="edit", arguments={"path": "a.py"}, write=True),
        ToolResult(call_id="w1", name="edit", output="edited", error=False, duration_ms=11),
        ToolCall(call_id="r4", name="read", arguments={"path": "a.py"}, write=False),
        ToolResult(call_id="r4", name="read", output="a again", error=False, duration_ms=2),
        ToolCall(call_id="r5", name="read", arguments={"path": "e.py"}, write=False),
        ToolResult(call_id="r5", name="read", output="e", error=False, duration_ms=3),
        ModelCompleted(model="openai:gpt-5", input_tokens=7, output_tokens=3, duration_ms=12),
        TurnCompleted(input_tokens=37, output_tokens=18),
    )

    record = turn_metrics(events).records[0]

    assert record.tool_calls == {"read": 5, "edit": 1}
    assert record.navigation == Navigation(
        read_calls=5,
        reads_before_first_write=3,
        write_calls=1,
        duration_ms=23,
        distinct_paths=4,
        repeat_opens=1,
        tokens_before_first_write=45,
    )


def test_turn_metrics_treats_a_read_only_turn_as_all_navigation() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = _turn_events(
        thread_id,
        turn_id,
        started_at,
        TurnStarted(message="just look", model="openai:gpt-5"),
        ModelCompleted(model="openai:gpt-5", input_tokens=8, output_tokens=2, duration_ms=20),
        ToolCall(call_id="r1", name="read", arguments={"path": "notes.md"}, write=False),
        ToolResult(call_id="r1", name="read", output="notes", error=False, duration_ms=9),
        ToolCall(call_id="g1", name="grep", arguments={"pattern": "TODO"}, write=False),
        ToolResult(call_id="g1", name="grep", output="none", error=False, duration_ms=5),
        ModelCompleted(model="openai:gpt-5", input_tokens=12, output_tokens=4, duration_ms=30),
        TurnCompleted(input_tokens=20, output_tokens=6),
    )

    record = turn_metrics(events).records[0]

    assert record.navigation == Navigation(
        read_calls=2,
        reads_before_first_write=2,
        write_calls=0,
        duration_ms=14,
        distinct_paths=1,
        repeat_opens=0,
        tokens_before_first_write=26,
    )


def test_turn_metrics_counts_a_repeated_path_as_one_distinct_and_one_repeat() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = _turn_events(
        thread_id,
        turn_id,
        started_at,
        TurnStarted(message="reopen", model="openai:gpt-5"),
        ToolCall(call_id="r1", name="read", arguments={"path": "src/main.py"}, write=False),
        ToolResult(call_id="r1", name="read", output="first", error=False, duration_ms=3),
        ToolCall(call_id="r2", name="read", arguments={"path": "src/main.py"}, write=False),
        ToolResult(call_id="r2", name="read", output="again", error=False, duration_ms=3),
        TurnCompleted(input_tokens=0, output_tokens=0),
    )

    record = turn_metrics(events).records[0]

    assert record.navigation.distinct_paths == 1
    assert record.navigation.repeat_opens == 1
    assert record.navigation.read_calls == 2


def test_turn_metrics_excludes_memory_and_skill_calls_from_navigation() -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = _turn_events(
        thread_id,
        turn_id,
        started_at,
        TurnStarted(message="memory first", model="openai:gpt-5"),
        ModelCompleted(model="openai:gpt-5", input_tokens=4, output_tokens=1, duration_ms=10),
        ToolCall(call_id="s1", name="skill", arguments={"name": "review"}, write=False),
        ToolResult(call_id="s1", name="skill", output="body", error=False, duration_ms=1),
        ToolCall(call_id="m1", name="memory_search", arguments={}, write=False),
        ToolResult(call_id="m1", name="memory_search", output="hit", error=False, duration_ms=2),
        ToolCall(call_id="m2", name="memory_open", arguments={}, write=False),
        ToolResult(call_id="m2", name="memory_open", output="node", error=False, duration_ms=2),
        ToolCall(call_id="r1", name="read", arguments={"path": "app.py"}, write=False),
        ToolResult(call_id="r1", name="read", output="app", error=False, duration_ms=7),
        ToolCall(call_id="memw", name="remember", arguments={"text": "fact"}, write=True),
        ToolResult(call_id="memw", name="remember", output="ok", error=False, duration_ms=4),
        ModelCompleted(model="openai:gpt-5", input_tokens=6, output_tokens=2, duration_ms=15),
        ToolCall(call_id="w1", name="edit", arguments={"path": "app.py"}, write=True),
        ToolResult(call_id="w1", name="edit", output="edited", error=False, duration_ms=8),
        TurnCompleted(input_tokens=10, output_tokens=3),
    )

    record = turn_metrics(events).records[0]

    assert record.navigation == Navigation(
        read_calls=1,
        reads_before_first_write=1,
        write_calls=1,
        duration_ms=7,
        distinct_paths=1,
        repeat_opens=0,
        tokens_before_first_write=13,
    )


def test_stats_get_averages_navigation_over_turns_that_wrote(tmp_path: Path) -> None:
    thread_id = uuid4()
    wrote_a = uuid4()
    wrote_b = uuid4()
    read_only = uuid4()
    closed_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        *_turn_events(
            thread_id,
            wrote_a,
            closed_at,
            TurnStarted(message="edit a", model="openai:gpt-5"),
            ModelCompleted(model="openai:gpt-5", input_tokens=10, output_tokens=6, duration_ms=20),
            ToolCall(call_id="r1", name="read", arguments={"path": "a.py"}, write=False),
            ToolResult(call_id="r1", name="read", output="a", error=False, duration_ms=4),
            ToolCall(call_id="r2", name="read", arguments={"path": "a.py"}, write=False),
            ToolResult(call_id="r2", name="read", output="a", error=False, duration_ms=4),
            ToolCall(call_id="w1", name="edit", arguments={"path": "a.py"}, write=True),
            ToolResult(call_id="w1", name="edit", output="ok", error=False, duration_ms=5),
            TurnCompleted(input_tokens=10, output_tokens=6),
        ),
        *_turn_events(
            thread_id,
            wrote_b,
            closed_at,
            TurnStarted(message="edit b", model="openai:gpt-5"),
            ModelCompleted(model="openai:gpt-5", input_tokens=20, output_tokens=10, duration_ms=30),
            ToolCall(call_id="r1", name="read", arguments={"path": "b.py"}, write=False),
            ToolResult(call_id="r1", name="read", output="b", error=False, duration_ms=8),
            ToolCall(call_id="w1", name="edit", arguments={"path": "b.py"}, write=True),
            ToolResult(call_id="w1", name="edit", output="ok", error=False, duration_ms=5),
            ToolCall(call_id="r2", name="read", arguments={"path": "c.py"}, write=False),
            ToolResult(call_id="r2", name="read", output="c", error=False, duration_ms=6),
            TurnCompleted(input_tokens=20, output_tokens=10),
        ),
        *_turn_events(
            thread_id,
            read_only,
            closed_at,
            TurnStarted(message="look only", model="openai:gpt-5"),
            ModelCompleted(model="openai:gpt-5", input_tokens=50, output_tokens=20, duration_ms=40),
            ToolCall(call_id="r1", name="read", arguments={"path": "c.py"}, write=False),
            ToolResult(call_id="r1", name="read", output="c", error=False, duration_ms=40),
            ToolCall(call_id="r2", name="read", arguments={"path": "d.py"}, write=False),
            ToolResult(call_id="r2", name="read", output="d", error=False, duration_ms=40),
            ToolCall(call_id="r3", name="read", arguments={"path": "e.py"}, write=False),
            ToolResult(call_id="r3", name="read", output="e", error=False, duration_ms=40),
            TurnCompleted(input_tokens=50, output_tokens=20),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.buckets[0].navigation == NavigationMeans(
        turns=2,
        read_calls=2.0,
        duration_ms=11.0,
        tokens_before_first_write=23.0,
        repeat_opens=0.5,
    )


def _event(
    sequence: int,
    thread_id: UUID,
    turn_id: UUID,
    timestamp: datetime,
    payload,
) -> Event:
    return Event(
        sequence=sequence,
        thread_id=thread_id,
        turn_id=turn_id,
        timestamp=timestamp,
        payload=payload,
    )


def _turn_events(
    thread_id: UUID,
    turn_id: UUID,
    started_at: datetime,
    *payloads: object,
) -> list[Event]:
    return [
        _event(sequence, thread_id, turn_id, started_at, payload)
        for sequence, payload in enumerate(payloads, start=1)
    ]


NO_SUBSCRIPTION_USE = [
    SubscriptionUse(usage_source=UsageSource.CLAUDE_SUBSCRIPTION),
    SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
    SubscriptionUse(usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION),
]


def _runs(claude: int = 0, chatgpt: int = 0) -> list[SourceRuns]:
    return [
        SourceRuns(usage_source=UsageSource.CLAUDE_SUBSCRIPTION, runs=claude),
        SourceRuns(usage_source=UsageSource.CHATGPT_SUBSCRIPTION, runs=chatgpt),
        SourceRuns(usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION, runs=0),
    ]


def _chat(**counts: object) -> OriginUse:
    return OriginUse.model_validate(
        {"origin": "user", "routine": None, "turns": 0, "no_work": 0, "failed": 0}
        | {"cost": None, "runs": _runs()}
        | counts
    )


def _routine(name: str, **counts: object) -> OriginUse:
    return _chat(origin="routine", routine=name, **counts)


def test_stats_get_marks_missing_start_metadata_as_unknown(tmp_path: Path) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    closed_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            closed_at,
            TurnCompleted(input_tokens=11, output_tokens=7),
        )
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert len(result.records) == 1
    assert result.records[0].model is None
    assert result.records[0].started_at is None
    assert result.records[0].duration_seconds is None
    assert result.records[0].origin is None
    assert result.buckets[0].mean_duration_seconds is None


@pytest.mark.parametrize(
    "origin",
    [
        UserOrigin(),
        RoutineOrigin(name=RoutineName("inbox"), trigger=RoutineTrigger.SCHEDULED),
        RoutineOrigin(name=RoutineName("inbox"), trigger=RoutineTrigger.MANUAL),
        RoutineOrigin(name=RoutineName("inbox"), trigger=RoutineTrigger.CATCH_UP),
        RoutineOrigin(
            name=RoutineName("babysit"),
            trigger=RoutineTrigger.SIGNAL,
            delivery_id=DeliveryId("delivery-7"),
        ),
    ],
    ids=["chat", "scheduled", "manual", "catch-up", "signal"],
)
def test_stats_get_carries_the_origin_its_turn_started_with(tmp_path: Path, origin: Origin) -> None:
    events = _turn_events(
        uuid4(),
        uuid4(),
        datetime(2026, 9, 1, 10, tzinfo=UTC),
        TurnStarted(message="Go", model="claude-sonnet-4-5", origin=origin),
        TurnCompleted(input_tokens=11, output_tokens=7),
    )

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert [record.origin for record in result.records] == [origin]


def test_stats_get_aggregates_closed_turns_by_utc_day(tmp_path: Path) -> None:
    thread_id = uuid4()
    completed_id = uuid4()
    failed_id = uuid4()
    monday = datetime(2026, 8, 31, 10, tzinfo=UTC)
    tuesday = datetime(2026, 9, 1, 11, tzinfo=UTC)
    events = [
        _event(1, thread_id, completed_id, monday, TurnStarted(message="one", model="model")),
        _event(
            2,
            thread_id,
            completed_id,
            monday + timedelta(seconds=10),
            ToolCall(call_id="bash-1", name="bash", arguments={}),
        ),
        _event(
            3,
            thread_id,
            completed_id,
            monday + timedelta(seconds=20),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ),
        _event(4, thread_id, failed_id, tuesday, TurnStarted(message="two", model="model")),
        _event(
            5,
            thread_id,
            failed_id,
            tuesday + timedelta(seconds=30),
            TurnFailed(code="INTERNAL", message="failed"),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.buckets == [
        StatsBucket(
            start=monday.date(),
            completed=1,
            failed=0,
            interrupted=0,
            input_tokens=11,
            output_tokens=7,
            recap_input_tokens=0,
            recap_output_tokens=0,
            cost=None,
            tool_calls={"bash": 1},
            memory_calls={},
            turns_without_memory=1,
            approvals_requested=0,
            mean_duration_seconds=20,
            good_ratings=0,
            bad_ratings=0,
            subscriptions=NO_SUBSCRIPTION_USE,
            origins=[_chat(turns=1)],
        ),
        StatsBucket(
            start=tuesday.date(),
            completed=0,
            failed=1,
            interrupted=0,
            input_tokens=0,
            output_tokens=0,
            recap_input_tokens=0,
            recap_output_tokens=0,
            cost=None,
            tool_calls={},
            memory_calls={},
            turns_without_memory=1,
            approvals_requested=0,
            mean_duration_seconds=30,
            good_ratings=0,
            bad_ratings=0,
            subscriptions=NO_SUBSCRIPTION_USE,
            origins=[_chat(turns=1, failed=1)],
        ),
    ]
    assert result.total == StatsSummary(
        completed=1,
        failed=1,
        interrupted=0,
        input_tokens=11,
        output_tokens=7,
        recap_input_tokens=0,
        recap_output_tokens=0,
        cost=None,
        tool_calls={"bash": 1},
        memory_calls={},
        turns_without_memory=2,
        approvals_requested=0,
        mean_duration_seconds=25,
        good_ratings=0,
        bad_ratings=0,
        subscriptions=NO_SUBSCRIPTION_USE,
        origins=[_chat(turns=2, failed=1)],
    )


def test_stats_get_skips_a_day_and_week_that_only_an_api_run_touches(tmp_path: Path) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    api_day = datetime(2026, 8, 24, 15, tzinfo=UTC)
    closed_at = datetime(2026, 9, 1, 11, tzinfo=UTC)
    api_run = DelegatedRun(
        usage_source=UsageSource.API,
        client="codex",
        models=["gpt-5"],
        input_tokens=9000,
        output_tokens=800,
        duration_ms=50_000,
        client_turns=4,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    events = [
        _event(
            1, thread_id, turn_id, api_day, TurnStarted(message="delegate", model="openai:gpt-5")
        ),
        _event(2, thread_id, turn_id, api_day + timedelta(minutes=1), RunDelegated(run=api_run)),
        _event(
            3,
            thread_id,
            turn_id,
            closed_at,
            RunDelegated(run=api_run.model_copy(update={"input_tokens": 4000})),
        ),
        _event(
            4,
            thread_id,
            turn_id,
            closed_at + timedelta(seconds=20),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ),
    ]
    dispatcher = build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events))

    daily = asyncio.run(dispatcher.dispatch("stats.get", {}, {Scope.INSTANCE_READ}))
    weekly = asyncio.run(dispatcher.dispatch("stats.get", {"by": "week"}, {Scope.INSTANCE_READ}))

    assert isinstance(daily, StatsGetResult)
    assert isinstance(weekly, StatsGetResult)
    assert [bucket.start for bucket in daily.buckets] == [closed_at.date()]
    assert [bucket.start for bucket in weekly.buckets] == [datetime(2026, 8, 31, tzinfo=UTC).date()]
    for summary in (daily.buckets[0], daily.total, weekly.buckets[0], weekly.total):
        assert summary.completed == 1
        assert summary.input_tokens == 11
        assert summary.output_tokens == 7
        assert summary.cost == 0.00008375
        assert summary.subscriptions == NO_SUBSCRIPTION_USE
        assert summary.navigation == NavigationMeans()


def test_stats_get_keeps_recap_latest_rating_and_every_closing_kind(tmp_path: Path) -> None:
    thread_id = uuid4()
    completed_id = uuid4()
    failed_id = uuid4()
    interrupted_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            completed_id,
            started_at,
            TurnStarted(message="complete", model="model"),
        ),
        _event(
            2,
            thread_id,
            completed_id,
            started_at + timedelta(seconds=1),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ),
        _event(
            3,
            thread_id,
            completed_id,
            started_at + timedelta(seconds=2),
            MemoryRecapped(node=None, input_tokens=13, output_tokens=5),
        ),
        _event(
            4,
            thread_id,
            completed_id,
            started_at + timedelta(seconds=3),
            TurnRated(verdict=TurnVerdict.GOOD),
        ),
        _event(
            5,
            thread_id,
            completed_id,
            started_at + timedelta(seconds=4),
            TurnRated(verdict=TurnVerdict.BAD, reason="Changed my mind"),
        ),
        _event(
            6,
            thread_id,
            failed_id,
            started_at,
            TurnStarted(message="fail", model="model"),
        ),
        _event(
            7,
            thread_id,
            failed_id,
            started_at + timedelta(seconds=5),
            TurnFailed(code="INTERNAL", message="failed"),
        ),
        _event(
            8,
            thread_id,
            failed_id,
            started_at + timedelta(seconds=5),
            TurnRated(verdict=TurnVerdict.GOOD),
        ),
        _event(
            9,
            thread_id,
            interrupted_id,
            started_at,
            TurnStarted(message="interrupt", model="model"),
        ),
        _event(
            10,
            thread_id,
            interrupted_id,
            started_at + timedelta(seconds=6),
            TurnInterrupted(),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert [record.closing_kind for record in result.records] == [
        "completed",
        "failed",
        "interrupted",
    ]
    completed = result.records[0]
    assert completed.input_tokens == 24
    assert completed.output_tokens == 12
    assert completed.recap_input_tokens == 13
    assert completed.recap_output_tokens == 5
    assert completed.rating == TurnRated(
        verdict=TurnVerdict.BAD,
        reason="Changed my mind",
    )
    assert all(not record.memory_consulted for record in result.records)
    assert result.buckets[0].turns_without_memory == 3
    assert result.buckets[0].good_ratings == 1
    assert result.buckets[0].bad_ratings == 1


def test_stats_get_counts_write_memory_calls_without_marking_consulted(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    turn_id = uuid4()
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            turn_id,
            started_at,
            TurnStarted(message="write memory", model="model"),
        ),
        _event(
            2,
            thread_id,
            turn_id,
            started_at,
            ToolCall(call_id="remember-1", name="remember", arguments={}),
        ),
        _event(
            3,
            thread_id,
            turn_id,
            started_at,
            ToolResult(
                call_id="remember-1",
                name="remember",
                output="saved",
                error=False,
            ),
        ),
        _event(
            4,
            thread_id,
            turn_id,
            started_at,
            ToolCall(call_id="forget-1", name="forget", arguments={}),
        ),
        _event(
            5,
            thread_id,
            turn_id,
            started_at,
            ToolResult(
                call_id="forget-1",
                name="forget",
                output="forgotten",
                error=False,
            ),
        ),
        _event(
            6,
            thread_id,
            turn_id,
            started_at + timedelta(seconds=1),
            TurnCompleted(input_tokens=1, output_tokens=1),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get",
            {"records": True},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.records[0].memory_calls.model_dump() == {
        "search": 0,
        "open": 0,
        "remember": 1,
        "forget": 1,
    }
    assert result.records[0].memory_consulted is False
    assert result.records[0].memory_measured is False
    assert result.buckets[0].turns_without_memory == 1


def test_stats_get_groups_monday_week_and_applies_inclusive_bounds(tmp_path: Path) -> None:
    thread_id = uuid4()
    monday_id = uuid4()
    tuesday_id = uuid4()
    monday = datetime(2026, 8, 31, 10, tzinfo=UTC)
    tuesday = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        _event(
            1,
            thread_id,
            monday_id,
            monday,
            TurnStarted(message="one", model="outside:model"),
        ),
        _event(
            2,
            thread_id,
            monday_id,
            monday + timedelta(seconds=5),
            ModelCompleted(
                model="outside:model",
                input_tokens=1,
                output_tokens=1,
                duration_ms=5,
            ),
        ),
        _event(
            3,
            thread_id,
            monday_id,
            monday + timedelta(seconds=10),
            TurnCompleted(input_tokens=2, output_tokens=1),
        ),
        _event(
            4,
            thread_id,
            tuesday_id,
            tuesday,
            TurnStarted(message="two", model="inside:model"),
        ),
        _event(
            5,
            thread_id,
            tuesday_id,
            tuesday + timedelta(seconds=10),
            ModelCompleted(
                model="inside:model",
                input_tokens=1,
                output_tokens=1,
                duration_ms=5,
            ),
        ),
        _event(
            6,
            thread_id,
            tuesday_id,
            tuesday + timedelta(seconds=20),
            TurnCompleted(input_tokens=3, output_tokens=2),
        ),
    ]
    dispatcher = build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events))

    weekly = asyncio.run(
        dispatcher.dispatch("stats.get", {"by": "week", "records": True}, {Scope.INSTANCE_READ})
    )
    bounded = asyncio.run(
        dispatcher.dispatch(
            "stats.get",
            {
                "records": True,
                "since": tuesday + timedelta(seconds=20),
                "until": tuesday + timedelta(seconds=20),
            },
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(weekly, StatsGetResult)
    assert weekly.unpriced_models == ["inside:model", "outside:model"]
    assert len(weekly.buckets) == 1
    assert weekly.buckets[0].start == monday.date()
    assert weekly.buckets[0].completed == 2
    assert weekly.buckets[0].input_tokens == 5
    assert weekly.buckets[0].output_tokens == 3
    assert weekly.buckets[0].mean_duration_seconds == 15
    assert StatsBucketSize.WEEK == "week"
    assert weekly.warnings == [
        ModelCallMismatch(thread_id=thread_id, turn_id=monday_id),
        ModelCallMismatch(thread_id=thread_id, turn_id=tuesday_id),
    ]
    assert isinstance(bounded, StatsGetResult)
    assert bounded.unpriced_models == ["inside:model"]
    assert [record.turn_id for record in bounded.records] == [tuesday_id]
    assert [bucket.start for bucket in bounded.buckets] == [tuesday.date()]
    assert bounded.warnings == [ModelCallMismatch(thread_id=thread_id, turn_id=tuesday_id)]


def _delegating_turn(thread_id: UUID, at: datetime, run: DelegatedRun) -> list[Event]:
    """One turn that reports *run* at *at* and closes a minute later."""
    turn_id = uuid4()
    return [
        _event(1, thread_id, turn_id, at, TurnStarted(message="delegate", model="model")),
        _event(2, thread_id, turn_id, at, RunDelegated(run=run)),
        _event(
            3,
            thread_id,
            turn_id,
            at + timedelta(minutes=1),
            TurnCompleted(input_tokens=0, output_tokens=0),
        ),
    ]


def test_stats_get_counts_subscription_runs_in_each_plan_window_whatever_the_range(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 9, 30, 15, tzinfo=UTC)
    claude_run = DelegatedRun(
        usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
        client="claude-code",
        models=["claude-opus-5-5"],
        input_tokens=100,
        output_tokens=10,
        duration_ms=1_000,
        client_turns=1,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    chatgpt_run = claude_run.model_copy(
        update={"usage_source": UsageSource.CHATGPT_SUBSCRIPTION, "client": "codex"}
    )
    antigravity_run = claude_run.model_copy(
        update={"usage_source": UsageSource.ANTIGRAVITY_SUBSCRIPTION, "client": "agy"}
    )
    api_run = claude_run.model_copy(update={"usage_source": UsageSource.API, "client": "codex"})
    thread_id = uuid4()
    events = [
        event
        for at, run in [
            (now - timedelta(days=8), antigravity_run),
            (now - timedelta(days=3), antigravity_run),
            (now - timedelta(hours=2), antigravity_run),
            (now - timedelta(days=8), claude_run),
            (now - timedelta(days=6), claude_run),
            (now - timedelta(hours=6), claude_run),
            (now - timedelta(hours=1), claude_run),
            (now - timedelta(hours=4), claude_run),
            (now - timedelta(days=2), chatgpt_run),
            (now - timedelta(hours=1), api_run),
        ]
        for event in _delegating_turn(thread_id, at, run)
    ]
    dispatcher = build_dispatcher(
        tmp_path, event_log=historical_event_log(tmp_path, events), clock=lambda: now
    )

    whole = asyncio.run(dispatcher.dispatch("stats.get", {}, {Scope.INSTANCE_READ}))
    before = asyncio.run(
        dispatcher.dispatch(
            "stats.get",
            {"until": (now - timedelta(days=10)).isoformat()},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(whole, StatsGetResult)
    assert isinstance(before, StatsGetResult)
    assert before.records == []
    for result in (whole, before):
        assert [(use.usage_source, use.duration_seconds, use.runs) for use in result.plan_use] == [
            (UsageSource.CLAUDE_SUBSCRIPTION, 5 * 60 * 60, 2),
            (UsageSource.CLAUDE_SUBSCRIPTION, 7 * 24 * 60 * 60, 4),
            (UsageSource.CHATGPT_SUBSCRIPTION, 5 * 60 * 60, 0),
            (UsageSource.CHATGPT_SUBSCRIPTION, 7 * 24 * 60 * 60, 1),
            (UsageSource.ANTIGRAVITY_SUBSCRIPTION, 5 * 60 * 60, 1),
            (UsageSource.ANTIGRAVITY_SUBSCRIPTION, 7 * 24 * 60 * 60, 2),
        ]


def test_stats_get_from_a_time_leaves_a_run_of_a_turn_still_open_since_before_it_uncounted(
    tmp_path: Path,
) -> None:
    started_at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    run = DelegatedRun(
        usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
        client="claude-code",
        models=["claude-opus-5-5"],
        input_tokens=100,
        output_tokens=10,
        duration_ms=1_000,
        client_turns=1,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    open_turn = _delegating_turn(uuid4(), started_at, run)[:1]
    open_turn.append(
        _event(
            2,
            open_turn[0].thread_id,
            open_turn[0].turn_id,
            started_at + timedelta(hours=1),
            RunDelegated(run=run),
        )
    )
    dispatcher = build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, open_turn))

    result = asyncio.run(
        dispatcher.dispatch(
            "stats.get",
            {"since": (started_at + timedelta(minutes=30)).isoformat()},
            {Scope.INSTANCE_READ},
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.runs == []
    assert [use.runs for use in result.total.subscriptions] == [0, 0, 0]


def test_stats_get_splits_each_bucket_and_the_total_by_chat_and_routine(tmp_path: Path) -> None:
    thread_id = uuid4()
    day_one = datetime(2026, 9, 1, 10, tzinfo=UTC)
    day_two = datetime(2026, 9, 2, 10, tzinfo=UTC)
    claude_run = DelegatedRun(
        usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
        client="claude-code",
        models=["claude-opus-5-5"],
        input_tokens=100,
        output_tokens=10,
        duration_ms=1_000,
        client_turns=1,
        outcome=DelegatedRunOutcome.COMPLETED,
    )
    chatgpt_run = claude_run.model_copy(
        update={"usage_source": UsageSource.CHATGPT_SUBSCRIPTION, "client": "codex"}
    )
    api_run = claude_run.model_copy(update={"usage_source": UsageSource.API, "client": "codex"})
    digest = RoutineName("digest")
    events = [
        *_turn_events(
            thread_id,
            uuid4(),
            day_one,
            TurnStarted(message="Hi", model="openai:gpt-5", origin=UserOrigin()),
            RunDelegated(run=claude_run),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ),
        *_turn_events(
            thread_id,
            uuid4(),
            day_one,
            TurnStarted(
                message="Check",
                model="openai:gpt-5",
                origin=RoutineOrigin(name=RoutineName("inbox"), trigger=RoutineTrigger.SCHEDULED),
            ),
            TurnCompleted(input_tokens=0, output_tokens=0, outcome=CompletionOutcome.NO_WORK),
        ),
        *_turn_events(
            thread_id,
            uuid4(),
            day_one,
            TurnStarted(
                message="Sum up",
                model="unpriced:model",
                origin=RoutineOrigin(name=digest, trigger=RoutineTrigger.MANUAL),
            ),
            RunDelegated(run=chatgpt_run),
            RunDelegated(run=api_run),
            TurnFailed(code="INTERNAL", message="failed"),
        ),
        *_turn_events(thread_id, uuid4(), day_two, TurnCompleted(input_tokens=11, output_tokens=7)),
        *_turn_events(
            thread_id,
            uuid4(),
            day_two,
            TurnStarted(
                message="Sum up",
                model="openai:gpt-5",
                origin=RoutineOrigin(name=digest, trigger=RoutineTrigger.SCHEDULED),
            ),
            RunDelegated(run=claude_run),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ),
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get", {}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert [bucket.origins for bucket in result.buckets] == [
        [
            _chat(turns=1, cost=0.00008375, runs=_runs(claude=1)),
            _routine("digest", turns=1, failed=1, cost=None, runs=_runs(chatgpt=1)),
            _routine("inbox", no_work=1, cost=0),
        ],
        [
            _chat(turns=1, cost=None),
            _routine("digest", turns=1, cost=0.00008375, runs=_runs(claude=1)),
        ],
    ]
    assert result.total.origins == [
        _chat(turns=2, cost=0.00008375, runs=_runs(claude=1)),
        _routine("digest", turns=2, failed=1, cost=0.00008375, runs=_runs(claude=1, chatgpt=1)),
        _routine("inbox", no_work=1, cost=0),
    ]
    assert (result.total.completed, result.total.failed) == (4, 1)


def test_stats_get_keeps_a_renamed_routine_in_two_rows_and_always_totals_chat(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    events = [
        event
        for name in ("morning", "morning-brief")
        for event in _turn_events(
            thread_id,
            uuid4(),
            at,
            TurnStarted(
                message="Brief me",
                model="openai:gpt-5",
                origin=RoutineOrigin(name=RoutineName(name), trigger=RoutineTrigger.SCHEDULED),
            ),
            TurnCompleted(input_tokens=11, output_tokens=7),
        )
    ]

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=historical_event_log(tmp_path, events)).dispatch(
            "stats.get", {}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    renamed = [
        _routine("morning", turns=1, cost=0.00008375),
        _routine("morning-brief", turns=1, cost=0.00008375),
    ]
    assert [bucket.origins for bucket in result.buckets] == [renamed]
    assert result.total.origins == [_chat(cost=None), *renamed]


def test_stats_get_reads_a_log_from_before_origins_with_every_turn_under_chat(
    tmp_path: Path,
) -> None:
    thread_id = uuid4()
    at = datetime(2026, 9, 1, 10, tzinfo=UTC)
    records = []
    for turn_id in (uuid4(), uuid4()):
        for event in _turn_events(
            thread_id,
            turn_id,
            at,
            TurnStarted(message="Hi", model="openai:gpt-5"),
            TurnCompleted(input_tokens=11, output_tokens=7),
        ):
            stored = event.model_dump(mode="json") | {"sequence": len(records) + 1}
            stored["payload"].pop("origin", None)
            records.append(stored)
    write_events(tmp_path, records)

    result = asyncio.run(
        build_dispatcher(tmp_path, event_log=EventLog(tmp_path)).dispatch(
            "stats.get", {}, {Scope.INSTANCE_READ}
        )
    )

    assert isinstance(result, StatsGetResult)
    assert result.total.origins == [_chat(turns=2, cost=0.0001675)]


def test_stats_get_requires_instance_read_before_validating_payload(tmp_path: Path) -> None:
    result = asyncio.run(
        build_dispatcher(tmp_path).dispatch(
            "stats.get",
            {"unexpected": True},
            set(),
        )
    )

    assert isinstance(result, ErrorEnvelope)
    assert result.code is ErrorCode.PERMISSION_DENIED


def test_cli_stats_prints_buckets_and_totals_and_writes_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    dispatcher = build_dispatcher(
        instance.manifest.state_dir,
        event_log=event_log,
        turns=TurnConfig(
            fixed_turn_preparation,
            fixed_permission_ceiling,
            MetricsRunner(),
        ),
    )
    asyncio.run(_record_metrics_turn(dispatcher))
    closed = every_event(event_log)[-1]
    report_path = instance.manifest.state_dir / "stats.json"
    report_path.write_text("old report", encoding="utf-8")

    exit_code = main(["stats", str(instance_path)])

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.err == ""
    lines = output.out.splitlines()
    assert lines[0].split("\t") == [
        "bucket",
        "completed",
        "failed",
        "interrupted",
        "input",
        "output",
        "cache read",
        "cache creation",
        "recap input",
        "recap output",
        "cost",
        "tool calls",
        "memory search",
        "memory open",
        "remember",
        "forget",
        "without memory",
        "approvals",
        "policy denies",
        "user denies",
        "read tool ms",
        "write tool ms",
        "mean seconds",
        "good",
        "bad",
        "nav turns",
        "nav reads",
        "nav ms",
        "nav tokens",
        "nav repeats",
        "claude-subscription runs",
        "claude-subscription input",
        "claude-subscription output",
        "claude-subscription cache read",
        "claude-subscription cache creation",
        "claude-subscription ms",
        "chatgpt-subscription runs",
        "chatgpt-subscription input",
        "chatgpt-subscription output",
        "chatgpt-subscription cache read",
        "chatgpt-subscription cache creation",
        "chatgpt-subscription ms",
        "antigravity-subscription runs",
        "antigravity-subscription input",
        "antigravity-subscription output",
        "antigravity-subscription cache read",
        "antigravity-subscription cache creation",
        "antigravity-subscription ms",
    ]
    bucket_fields = lines[1].split("\t")
    assert bucket_fields[:22] == [
        closed.timestamp.date().isoformat(),
        "1",
        "0",
        "0",
        "11",
        "7",
        "0",
        "0",
        "0",
        "0",
        "0.00008375",
        "bash=2,memory_open=1,memory_search=1",
        "1",
        "1",
        "0",
        "0",
        "0",
        "1",
        "1",
        "1",
        "4",
        "10",
    ]
    assert float(bucket_fields[22]) >= 0
    assert bucket_fields[23:] == [
        "0",
        "0",
        "1",
        "0.000",
        "0.000",
        "0.000",
        "0.000",
        *["0"] * 18,
    ]
    total_fields = lines[2].split("\t")
    assert total_fields[0] == "total"
    assert total_fields[1:] == bucket_fields[1:]
    report = StatsGetResult.model_validate_json(report_path.read_text())
    assert len(report.records) == 1
    assert report.records[0].turn_id == closed.turn_id
    assert report.records[0].prompt_version == "123456789abc"
    assert report.records[0].origin == UserOrigin()
    assert report.records[0].navigation == Navigation(
        read_calls=0,
        write_calls=2,
        duration_ms=0,
        distinct_paths=0,
        repeat_opens=0,
        tokens_before_first_write=0,
    )
    assert report.buckets[0].start == closed.timestamp.date()
    assert report.buckets[0].origins == [_chat(turns=1, cost=0.00008375)]
    assert report.total.origins == [_chat(turns=1, cost=0.00008375)]
    assert report.buckets[0].navigation == NavigationMeans(
        turns=1,
        read_calls=0.0,
        duration_ms=0.0,
        tokens_before_first_write=0.0,
        repeat_opens=0.0,
    )


def test_cli_stats_omits_a_zero_row_for_an_api_run_on_an_empty_day(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)
    instance = load_instance(instance_path)
    api_day = datetime(2026, 8, 24, 15, tzinfo=UTC)
    closed_at = datetime(2026, 9, 1, 11, tzinfo=UTC)
    timestamps = iter((api_day, api_day + timedelta(minutes=1), closed_at, closed_at))
    event_log = EventLog(instance.manifest.state_dir, clock=lambda: next(timestamps))
    thread_id = uuid4()
    turn_id = uuid4()
    api_run = DelegatedRun(
        usage_source=UsageSource.API,
        client="codex",
        models=["gpt-5"],
        input_tokens=9000,
        output_tokens=800,
        duration_ms=50_000,
        client_turns=4,
        outcome=DelegatedRunOutcome.COMPLETED,
    )

    async def append_turn() -> None:
        await event_log.append(
            thread_id, turn_id, TurnStarted(message="delegate", model="openai:gpt-5")
        )
        await event_log.append(thread_id, turn_id, RunDelegated(run=api_run))
        await event_log.append(
            thread_id,
            turn_id,
            RunDelegated(run=api_run.model_copy(update={"input_tokens": 4000})),
        )
        await event_log.append(thread_id, turn_id, TurnCompleted(input_tokens=11, output_tokens=7))

    asyncio.run(append_turn())

    day_code = main(["stats", str(instance_path)])
    day_output = capsys.readouterr()
    week_code = main(["stats", str(instance_path), "--by", "week"])
    week_output = capsys.readouterr()

    assert day_code == 0
    assert week_code == 0
    assert day_output.err == ""
    assert week_output.err == ""
    day_lines = day_output.out.splitlines()
    week_lines = week_output.out.splitlines()
    assert [line.split("\t")[0] for line in day_lines] == ["bucket", "2026-09-01", "total"]
    assert [line.split("\t")[0] for line in week_lines] == ["bucket", "2026-08-31", "total"]
    cost_column = day_lines[0].split("\t").index("cost")
    for line in (*day_lines[1:], *week_lines[1:]):
        fields = line.split("\t")
        assert fields[cost_column] == "0.00008375"
        assert fields[1:5] == ["1", "0", "0", "11"]
        assert fields[-18:] == ["0"] * 18


def test_cli_stats_prints_navigation_from_a_hand_written_log(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    thread_id = uuid4()
    wrote_id = uuid4()
    read_only_id = uuid4()

    async def append_turns() -> None:
        for payload in (
            TurnStarted(message="edit", model="openai:gpt-5"),
            ModelCompleted(model="openai:gpt-5", input_tokens=10, output_tokens=5, duration_ms=20),
            ToolCall(call_id="r1", name="read", arguments={"path": "a.py"}, write=False),
            ToolResult(call_id="r1", name="read", output="a", error=False, duration_ms=4),
            ToolCall(call_id="r2", name="read", arguments={"path": "a.py"}, write=False),
            ToolResult(call_id="r2", name="read", output="a", error=False, duration_ms=6),
            ToolCall(call_id="w1", name="edit", arguments={"path": "a.py"}, write=True),
            ToolResult(call_id="w1", name="edit", output="ok", error=False, duration_ms=8),
            TurnCompleted(input_tokens=10, output_tokens=5),
        ):
            await event_log.append(thread_id, wrote_id, payload)
        for payload in (
            TurnStarted(message="look", model="openai:gpt-5"),
            ModelCompleted(model="openai:gpt-5", input_tokens=40, output_tokens=10, duration_ms=20),
            ToolCall(call_id="r1", name="read", arguments={"path": "b.py"}, write=False),
            ToolResult(call_id="r1", name="read", output="b", error=False, duration_ms=50),
            TurnCompleted(input_tokens=40, output_tokens=10),
        ):
            await event_log.append(thread_id, read_only_id, payload)

    asyncio.run(append_turns())

    exit_code = main(["stats", str(instance_path)])

    output = capsys.readouterr()
    assert exit_code == 0
    header = output.out.splitlines()[0].split("\t")
    bucket = output.out.splitlines()[1].split("\t")
    assert header[25:30] == ["nav turns", "nav reads", "nav ms", "nav tokens", "nav repeats"]
    assert bucket[25:30] == ["1", "2.000", "10.000", "15.000", "1.000"]
    report = StatsGetResult.model_validate_json(
        (instance.manifest.state_dir / "stats.json").read_text()
    )
    assert report.records[0].navigation == Navigation(
        read_calls=2,
        reads_before_first_write=2,
        write_calls=1,
        duration_ms=10,
        distinct_paths=1,
        repeat_opens=1,
        tokens_before_first_write=15,
    )
    assert report.records[1].navigation == Navigation(
        read_calls=1,
        reads_before_first_write=1,
        write_calls=0,
        duration_ms=50,
        distinct_paths=1,
        repeat_opens=0,
        tokens_before_first_write=50,
    )
    assert report.buckets[0].navigation == NavigationMeans(
        turns=1,
        read_calls=2.0,
        duration_ms=10.0,
        tokens_before_first_write=15.0,
        repeat_opens=1.0,
    )


def test_cli_stats_warns_once_with_every_unpriced_model(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    thread_id = uuid4()

    async def append_turn(model: str) -> None:
        turn_id = uuid4()
        await event_log.append(
            thread_id,
            turn_id,
            TurnStarted(message="unknown", model=model),
        )
        await event_log.append(
            thread_id,
            turn_id,
            TurnCompleted(input_tokens=100, output_tokens=10),
        )

    asyncio.run(append_turn("other:zeta"))
    asyncio.run(append_turn("other:alpha"))

    exit_code = main(["stats", str(instance_path)])

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.err == "warning: unpriced models: other:alpha, other:zeta\n"
    lines = output.out.splitlines()
    assert "\tcost\t" in lines[0]
    cost_column = lines[0].split("\t").index("cost")
    assert lines[1].split("\t")[cost_column] == "unknown"
    assert lines[2].split("\t")[cost_column] == "unknown"


def test_cli_stats_prints_a_model_call_mismatch_warning(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    thread_id = uuid4()
    turn_id = uuid4()

    async def append_turn() -> None:
        await event_log.append(
            thread_id,
            turn_id,
            TurnStarted(message="mismatch", model="openai:gpt-5"),
        )
        await event_log.append(
            thread_id,
            turn_id,
            ModelCompleted(
                model="openai:gpt-5",
                input_tokens=3,
                output_tokens=2,
                duration_ms=10,
            ),
        )
        await event_log.append(
            thread_id,
            turn_id,
            TurnCompleted(input_tokens=4, output_tokens=2),
        )

    asyncio.run(append_turn())

    exit_code = main(["stats", str(instance_path)])

    output = capsys.readouterr()
    assert exit_code == 0
    assert output.err == (
        f"warning: Model call totals for turn {turn_id} on thread {thread_id} do not match "
        "its closing totals.\n"
    )


def test_cli_stats_rejects_a_range_without_timezone(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    instance_path = tmp_path / "alice"
    init_instance(instance_path)

    exit_code = main(["stats", str(instance_path), "--since", "2026-09-01T12:00:00"])

    output = capsys.readouterr()
    assert exit_code == 1
    assert output.out == ""
    assert output.err == (
        "--since and --until must be ISO 8601 times with a timezone, "
        "for example 2026-08-28T12:00:00Z\n"
    )
