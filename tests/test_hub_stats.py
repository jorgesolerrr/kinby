"""The hub adds up usage across its running instances and stores none of it."""

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta, timezone
from statistics import median
from uuid import UUID, uuid4

import pytest
from aiohttp import web

from kinby.contracts import (
    STATS_RUNS,
    STATS_SUMMARY,
    ApiUse,
    ControlToken,
    ErrorCode,
    ErrorEnvelope,
    ErrorFrame,
    FactoryRunStatus,
    FrameId,
    Line,
    MemoryCallCounts,
    OriginUse,
    PlanLimit,
    PlanUse,
    ResultFrame,
    RoutineName,
    RunTokens,
    RunTotals,
    RunWeek,
    Scope,
    SourceRuns,
    StatsBucket,
    StatsBucketSize,
    StatsGetCommand,
    StatsGetResult,
    StatsRunsCommand,
    StatsRunsResult,
    StatsSummary,
    StepAttempts,
    StepEnding,
    StepResult,
    SubscriptionUse,
    UsageSource,
)
from kinby.core.dispatcher import build_dispatcher
from kinby.hub import (
    ControlEndpoint,
    ControlUnreachable,
    HttpInstanceControl,
    Hub,
    IncompatibleLifecycleEndpoint,
)
from kinby.hub.usage import Uncounted, summed_usage
from tests.test_contract_server import TOKEN, served_dispatcher
from tests.test_factory_runs import factory_hub, handed_in, settled, started, started_line
from tests.test_hub import (
    FakeControl,
    FakeRuntime,
    control_server,
    created_instance,
    hub_at,
    hub_client,
    started_instance,
)

_DAY = date(2026, 9, 25)
#: A factory whose review sends the work back to its fix, and whose publish is retried once.
_REVIEW = """\
name: checks
requires: { image: coder }
work_item: { issue: int }
steps:
  - { id: fix, kind: command, run: ["make fix"] }
  - id: review
    kind: command
    run: ["make review"]
    outcomes: { clean: next, changes: { back: fix, max: 3 }, hopeless: stop, merged: done }
  - id: publish
    kind: command
    run: ["make publish"]
    retry: 1
"""
_FIXED = StepResult(ending=StepEnding.CLEAN)


def _used(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost: float | None = None,
    claude: SubscriptionUse | None = None,
    antigravity: SubscriptionUse | None = None,
) -> StatsSummary:
    """One routine turn, and the runs it made."""
    subscriptions = [
        claude or SubscriptionUse(usage_source=UsageSource.CLAUDE_SUBSCRIPTION),
        SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
        antigravity or SubscriptionUse(usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION),
    ]
    return StatsSummary(
        completed=1,
        failed=0,
        interrupted=0,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        recap_input_tokens=0,
        recap_output_tokens=0,
        cost=cost,
        tool_calls={},
        memory_calls=MemoryCallCounts(),
        turns_without_memory=0,
        approvals_requested=0,
        mean_duration_seconds=None,
        good_ratings=0,
        bad_ratings=0,
        subscriptions=subscriptions,
        origins=[
            OriginUse(
                origin="routine",
                routine=RoutineName("inbox"),
                turns=1,
                no_work=0,
                failed=0,
                cost=cost,
                runs=[
                    SourceRuns(usage_source=use.usage_source, runs=use.runs)
                    for use in subscriptions
                ],
            )
        ],
    )


def _plan_use(
    claude: tuple[int, int], chatgpt: tuple[int, int], antigravity: tuple[int, int] = (0, 0)
) -> list[PlanUse]:
    """Each subscription's runs in its 5-hour and 7-day windows."""
    return [
        PlanUse(usage_source=source, duration_seconds=seconds, runs=runs)
        for source, counts in [
            (UsageSource.CLAUDE_SUBSCRIPTION, claude),
            (UsageSource.CHATGPT_SUBSCRIPTION, chatgpt),
            (UsageSource.ANTIGRAVITY_SUBSCRIPTION, antigravity),
        ]
        for seconds, runs in zip([18_000, 604_800], counts, strict=True)
    ]


def _answer(
    total: StatsSummary,
    limits: list[PlanLimit] | None = None,
    plan_use: list[PlanUse] | None = None,
) -> StatsGetResult:
    return StatsGetResult(
        records=[],
        buckets=[StatsBucket(start=_DAY, **total.model_dump())],
        total=total,
        plan_use=plan_use or _plan_use((0, 0), (0, 0)),
        limits=limits or [],
        unpriced_models=[],
        runs=[],
    )


def _address(instance_id: object) -> str:
    return f"http://kinby-{instance_id}:8787"


def test_the_hub_adds_up_usage_across_two_running_instances(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        first = await started_instance(client, hub)
        second = await started_instance(client, hub, name="bob")
        first_answer = _answer(
            _used(
                input_tokens=100,
                output_tokens=20,
                cost=0.5,
                claude=SubscriptionUse(
                    usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                    runs=1,
                    input_tokens=1000,
                    output_tokens=200,
                    cache_read_tokens=800,
                    duration_ms=60_000,
                ),
                antigravity=SubscriptionUse(
                    usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                    runs=1,
                    input_tokens=500,
                    output_tokens=50,
                    duration_ms=30_000,
                ),
            )
        )
        second_answer = _answer(
            _used(
                input_tokens=50,
                output_tokens=10,
                cost=0.25,
                claude=SubscriptionUse(
                    usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                    runs=2,
                    input_tokens=3000,
                    output_tokens=400,
                    cache_read_tokens=2000,
                    duration_ms=120_000,
                ),
                antigravity=SubscriptionUse(
                    usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                    runs=3,
                    input_tokens=900,
                    output_tokens=70,
                    cache_read_tokens=300,
                    duration_ms=45_000,
                ),
            )
        )
        control.usage[_address(first.instance_id)] = first_answer
        control.usage[_address(second.instance_id)] = second_answer
        asked = StatsGetCommand(
            since=datetime(2026, 9, 25, 10, tzinfo=UTC),
            until=datetime(2026, 9, 25, 15, tzinfo=UTC),
            by=StatsBucketSize.WEEK,
        )

        summary = await hub_client(hub, {Scope.HUB_READ}).call(STATS_SUMMARY, asked)

        assert not isinstance(summary, ErrorEnvelope)
        assert control.stats_asked == [asked, asked]
        assert summary.buckets == {
            first.instance_id: first_answer.buckets,
            second.instance_id: second_answer.buckets,
        }
        assert [bucket.origins for bucket in summary.buckets[first.instance_id]] == [
            first_answer.total.origins
        ]
        assert summary.api == ApiUse(input_tokens=150, output_tokens=30, cost=0.75)
        assert summary.subscriptions == [
            SubscriptionUse(
                usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                runs=3,
                input_tokens=4000,
                output_tokens=600,
                cache_read_tokens=2800,
                duration_ms=180_000,
            ),
            SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
            SubscriptionUse(
                usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                runs=4,
                input_tokens=1400,
                output_tokens=120,
                cache_read_tokens=300,
                duration_ms=75_000,
            ),
        ]
        assert summary.limits == []
        assert summary.skipped == []
        assert summary.unreachable == []

    asyncio.run(scenario())


def test_a_stopped_instance_is_skipped_and_named(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        running = await started_instance(client, hub)
        stopped = await created_instance(client, name="bob")
        answer = _answer(_used(input_tokens=100, output_tokens=20, cost=0.5))
        control.usage[_address(running.instance_id)] = answer

        summary = await client.call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert len(control.stats_asked) == 1
        assert summary.buckets == {running.instance_id: answer.buckets}
        assert summary.api == ApiUse(input_tokens=100, output_tokens=20, cost=0.5)
        assert summary.skipped == [stopped.instance_id]
        assert summary.unreachable == []

    asyncio.run(scenario())


def test_an_instance_that_does_not_answer_in_time_is_unreachable_and_the_rest_count(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("kinby.hub.service.STATS_SECONDS", 0.05)

    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        answering = await started_instance(client, hub)
        silent = await started_instance(client, hub, name="bob")
        answer = _answer(_used(input_tokens=100, output_tokens=20, cost=0.5))
        control.usage[_address(answering.instance_id)] = answer

        summary = await client.call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert summary.buckets == {answering.instance_id: answer.buckets}
        assert summary.api == ApiUse(input_tokens=100, output_tokens=20, cost=0.5)
        assert summary.skipped == []
        assert summary.unreachable == [silent.instance_id]

    asyncio.run(scenario())


def test_an_instance_on_an_older_core_is_outdated_and_logged_and_the_rest_count(
    tmp_path, caplog: pytest.LogCaptureFixture
):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        answering = await started_instance(client, hub)
        older = await started_instance(client, hub, name="bob")
        answer = _answer(_used(input_tokens=100, output_tokens=20, cost=0.5))
        control.usage[_address(answering.instance_id)] = answer
        control.usage[_address(older.instance_id)] = IncompatibleLifecycleEndpoint(
            "The answer to the stats call could not be read: plan_use Field required"
        )

        with caplog.at_level(logging.WARNING):
            summary = await client.call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert summary.buckets == {answering.instance_id: answer.buckets}
        assert summary.api == ApiUse(input_tokens=100, output_tokens=20, cost=0.5)
        assert summary.outdated == [older.instance_id]
        assert summary.unreachable == []
        [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert str(older.instance_id) in warning.getMessage()
        assert "plan_use Field required" in warning.getMessage()

    asyncio.run(scenario())


def test_an_instance_the_hub_cannot_connect_to_is_unreachable(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        closed = await started_instance(client, hub)
        control.usage[_address(closed.instance_id)] = ControlUnreachable(
            "Cannot connect to host kinby-instance:8787"
        )

        summary = await client.call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert summary.unreachable == [closed.instance_id]
        assert summary.outdated == []

    asyncio.run(scenario())


def test_limits_merge_to_the_latest_reset_per_usage_source(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        first = await started_instance(client, hub)
        second = await started_instance(client, hub, name="bob")
        control.usage[_address(first.instance_id)] = _answer(
            _used(),
            [
                PlanLimit(
                    usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                    resets_at=datetime(2026, 9, 25, 20, 40, tzinfo=UTC),
                ),
                PlanLimit(
                    usage_source=UsageSource.CHATGPT_SUBSCRIPTION,
                    resets_at=datetime(2026, 9, 25, 16, tzinfo=UTC),
                ),
                PlanLimit(
                    usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                    resets_at=datetime(2026, 9, 25, 17, tzinfo=UTC),
                ),
            ],
        )
        control.usage[_address(second.instance_id)] = _answer(
            _used(),
            [
                PlanLimit(
                    usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                    resets_at=datetime(2026, 9, 25, 18, 40, tzinfo=UTC),
                ),
                PlanLimit(
                    usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                    resets_at=datetime(2026, 9, 25, 19, tzinfo=UTC),
                ),
            ],
        )

        summary = await client.call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert summary.limits == [
            PlanLimit(
                usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                resets_at=datetime(2026, 9, 25, 20, 40, tzinfo=UTC),
            ),
            PlanLimit(
                usage_source=UsageSource.CHATGPT_SUBSCRIPTION,
                resets_at=datetime(2026, 9, 25, 16, tzinfo=UTC),
            ),
            PlanLimit(
                usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION,
                resets_at=datetime(2026, 9, 25, 19, tzinfo=UTC),
            ),
        ]

    asyncio.run(scenario())


def test_plan_use_sums_each_source_and_window_over_the_counted_instances_only():
    summary = summed_usage(
        {
            uuid4(): _answer(_used(), plan_use=_plan_use((1, 3), (0, 2), (1, 2))),
            uuid4(): _answer(_used(), plan_use=_plan_use((2, 4), (1, 1), (0, 5))),
            uuid4(): Uncounted.SKIPPED,
            uuid4(): Uncounted.UNREACHABLE,
            uuid4(): Uncounted.OUTDATED,
        }
    )

    assert summary.plan_use == _plan_use((3, 7), (1, 3), (1, 7))


def test_the_hub_reads_an_instance_s_stats_over_its_control_route(tmp_path):
    async def scenario() -> StatsGetResult:
        async with served_dispatcher(build_dispatcher(tmp_path)) as address:
            return await HttpInstanceControl().stats(
                ControlEndpoint(address=f"http://{address.host}:{address.port}", token=TOKEN),
                StatsGetCommand(by=StatsBucketSize.WEEK),
            )

    read = asyncio.run(scenario())

    assert read.records == []
    assert read.buckets == []
    assert read.plan_use == _plan_use((0, 0), (0, 0))


def test_a_stats_answer_from_an_older_core_is_an_incompatible_endpoint():
    """A core from before ``plan_use`` answers with a body this hub cannot read."""
    older = _answer(_used()).model_dump(mode="json", exclude={"plan_use"})

    async def answer(opened: web.WebSocketResponse) -> None:
        await opened.receive()
        await opened.send_str(ResultFrame(id=FrameId("1"), result=older).model_dump_json())

    async def scenario() -> None:
        async with control_server(answer) as endpoint:
            with pytest.raises(IncompatibleLifecycleEndpoint, match="plan_use") as raised:
                await HttpInstanceControl().stats(endpoint, StatsGetCommand())
            assert not isinstance(raised.value, ControlUnreachable)

    asyncio.run(scenario())


def test_a_core_that_does_not_know_stats_get_is_an_incompatible_endpoint():
    async def refuse(opened: web.WebSocketResponse) -> None:
        await opened.receive()
        await opened.send_str(
            ErrorFrame(
                id=FrameId("1"),
                error=ErrorEnvelope(
                    code=ErrorCode.NOT_FOUND,
                    message='Method "stats.get" was not found.',
                    retryable=False,
                ),
            ).model_dump_json()
        )

    async def scenario() -> None:
        async with control_server(refuse) as endpoint:
            with pytest.raises(IncompatibleLifecycleEndpoint, match=r"stats\.get"):
                await HttpInstanceControl().stats(endpoint, StatsGetCommand())

    asyncio.run(scenario())


def test_a_stats_call_that_cannot_connect_is_unreachable():
    nobody = ControlEndpoint(address="http://127.0.0.1:1", token=ControlToken("token"))

    with pytest.raises(ControlUnreachable):
        asyncio.run(HttpInstanceControl().stats(nobody, StatsGetCommand()))


def _tokens(run_id: UUID, *, input_tokens: int, cost: float | None, claude: int = 0) -> RunTokens:
    """A run's tokens in one instance: its turns at *input_tokens*, and a Claude run of *claude*."""
    return RunTokens(
        run_id=run_id,
        api=ApiUse(input_tokens=input_tokens, output_tokens=input_tokens // 10, cost=cost),
        subscriptions=[
            SubscriptionUse(
                usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                runs=1 if claude else 0,
                input_tokens=claude,
                output_tokens=claude // 5,
            ),
            SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
        ],
    )


async def _owned_line(hub: Hub, runtime: FakeRuntime) -> Line:
    """The checks factory set up on a workbench under the home instance, both started."""
    recovery = await hub.recover()
    assert recovery.home is not None
    await started(hub_client(hub), runtime, recovery.home)
    return await started_line(hub, runtime)


def _reviewed(outcome: str) -> StepResult:
    return StepResult(ending=StepEnding.CLEAN, outcome=outcome)


def _failing(summary: str) -> StepResult:
    return StepResult(ending=StepEnding.FAILED, summary=summary)


def test_run_usage_joins_each_instances_tokens_with_the_attempts_of_a_lines_runs(tmp_path):
    control = FakeControl()
    control.step_results = [
        _FIXED,
        _reviewed("changes"),
        _FIXED,
        _reviewed("clean"),
        _failing('"make publish" exited with code 1.'),
    ]
    runtime = FakeRuntime()
    hub = factory_hub(tmp_path / "hub", control, runtime, {"factory.yaml": _REVIEW})

    async def scenario() -> None:
        line = await _owned_line(hub, runtime)
        reviewer = await started_instance(hub_client(hub), hub, name="bob")
        reworked = (await settled(hub, (await handed_in(hub, line, 7)).run_id)).run
        clean = (await settled(hub, (await handed_in(hub, line, 8)).run_id)).run
        control.usage[_address(line.owner_id)] = _answer(_used()).model_copy(
            update={
                "runs": [
                    _tokens(reworked.run_id, input_tokens=100, cost=0.5, claude=1000),
                    _tokens(clean.run_id, input_tokens=10, cost=None),
                ]
            }
        )
        control.usage[_address(reviewer.instance_id)] = _answer(_used()).model_copy(
            update={
                "runs": [
                    _tokens(reworked.run_id, input_tokens=50, cost=0.25).model_copy(
                        update={"recalled_fact": True}
                    )
                ]
            }
        )

        usage = await hub_client(hub, {Scope.HUB_READ}).call(
            STATS_RUNS, StatsRunsCommand(line_id=line.line_id)
        )

        assert isinstance(usage, StatsRunsResult), usage
        assert [run.run for run in usage.runs] == [reworked, clean]
        first, second = usage.runs
        assert first.api == ApiUse(input_tokens=150, output_tokens=15, cost=0.75)
        assert first.subscriptions == [
            SubscriptionUse(
                usage_source=UsageSource.CLAUDE_SUBSCRIPTION,
                runs=1,
                input_tokens=1000,
                output_tokens=200,
            ),
            SubscriptionUse(usage_source=UsageSource.CHATGPT_SUBSCRIPTION),
            SubscriptionUse(usage_source=UsageSource.ANTIGRAVITY_SUBSCRIPTION),
        ]
        assert first.attempts == [
            StepAttempts(step="fix", attempts=2),
            StepAttempts(step="review", attempts=2),
            StepAttempts(step="publish", attempts=2),
        ]
        durations = [(run.updated_at - run.created_at).total_seconds() for run in (reworked, clean)]
        assert (first.tokens, first.retries, first.send_backs) == (1365, 1, 1)
        assert (second.tokens, second.api.cost) == (11, None)
        assert (second.retries, second.send_backs) == (0, 0)
        assert [first.duration_seconds, second.duration_seconds] == durations
        assert [first.recalled_fact, second.recalled_fact] == [True, False]
        created = reworked.created_at.astimezone(UTC).date()
        assert usage.weeks == [
            RunWeek(
                start=created - timedelta(days=created.weekday()),
                runs=2,
                tokens=688,
                attempts=4.5,
                duration_seconds=median(durations),
            )
        ]
        assert (usage.skipped, usage.unreachable, usage.outdated) == ([], [], [])

    asyncio.run(scenario())


def test_run_usage_reads_a_run_made_before_lines_from_the_instance_that_handed_it_in(tmp_path):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = factory_hub(tmp_path / "hub", control, runtime)

    async def scenario() -> None:
        alice = (await started_instance(hub_client(hub), hub)).instance_id
        reviewer = await started_instance(hub_client(hub), hub, name="bob")
        run, _ = hub.registry.open_run(alice, "checks", {"issue": 7}, "test")
        control.usage[_address(alice)] = _answer(_used()).model_copy(
            update={"runs": [_tokens(run.run_id, input_tokens=100, cost=0.5)]}
        )
        control.usage[_address(reviewer.instance_id)] = _answer(_used()).model_copy(
            update={"runs": [_tokens(run.run_id, input_tokens=50, cost=0.25)]}
        )

        usage = await hub_client(hub, {Scope.HUB_READ}).call(
            STATS_RUNS, StatsRunsCommand(instance_id=alice)
        )

        assert isinstance(usage, StatsRunsResult), usage
        [read] = usage.runs
        assert (read.run.run_id, read.run.line_id) == (run.run_id, None)
        assert read.api == ApiUse(input_tokens=150, output_tokens=15, cost=0.75)

    asyncio.run(scenario())


def test_a_failure_that_stopped_the_run_is_no_retry(tmp_path):
    control = FakeControl()
    control.step_results = [_failing('"uv run pytest" exited with code 1.')]
    runtime = FakeRuntime()
    hub = factory_hub(tmp_path / "hub", control, runtime)

    async def scenario() -> None:
        line = await _owned_line(hub, runtime)
        stopped = (await settled(hub, (await handed_in(hub, line, 7)).run_id)).run
        control.usage[_address(line.owner_id)] = _answer(_used())

        usage = await hub_client(hub, {Scope.HUB_READ}).call(
            STATS_RUNS, StatsRunsCommand(line_id=line.line_id)
        )

        assert isinstance(usage, StatsRunsResult), usage
        assert stopped.status is FactoryRunStatus.NEEDS_HUMAN
        [run] = usage.runs
        assert (run.attempts, run.retries, run.duration_seconds) == (
            [StepAttempts(step="test", attempts=1)],
            0,
            None,
        )

    asyncio.run(scenario())


def test_run_usage_holds_only_the_runs_created_in_the_range_in_any_timezone(tmp_path):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = factory_hub(tmp_path / "hub", control, runtime)

    async def scenario() -> None:
        line = await _owned_line(hub, runtime)
        runs = [(await settled(hub, (await handed_in(hub, line, i)).run_id)).run for i in (7, 8, 9)]
        control.usage[_address(line.owner_id)] = _answer(_used())
        middle = runs[1].created_at
        east = timezone(timedelta(hours=5))

        usage = await hub_client(hub, {Scope.HUB_READ}).call(
            STATS_RUNS,
            StatsRunsCommand(line_id=line.line_id, since=middle.astimezone(east), until=middle),
        )

        assert isinstance(usage, StatsRunsResult), usage
        assert [run.run.run_id for run in usage.runs] == [runs[1].run_id]

    asyncio.run(scenario())


def test_run_usage_counts_a_core_without_run_tokens_as_outdated(tmp_path):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = factory_hub(tmp_path / "hub", control, runtime)

    async def scenario() -> None:
        line = await _owned_line(hub, runtime)
        older = await started_instance(hub_client(hub), hub, name="bob")
        await settled(hub, (await handed_in(hub, line, 7)).run_id)
        control.usage[_address(line.owner_id)] = _answer(_used()).model_copy(update={"runs": []})
        control.usage[_address(older.instance_id)] = StatsGetResult.model_validate(
            _answer(_used()).model_dump(exclude={"runs"})
        )

        usage = await hub_client(hub, {Scope.HUB_READ}).call(
            STATS_RUNS, StatsRunsCommand(line_id=line.line_id)
        )

        assert isinstance(usage, StatsRunsResult), usage
        assert usage.outdated == [older.instance_id]

    asyncio.run(scenario())


def test_the_summary_counts_each_instances_runs_and_a_run_in_two_instances_once(tmp_path):
    async def scenario() -> None:
        control = FakeControl()
        hub = hub_at(tmp_path / "hub", control=control)
        client = hub_client(hub)
        coder = await started_instance(client, hub)
        reviewer = await started_instance(client, hub, name="bob")
        stopped = await created_instance(client, name="carol")
        shared, solo = uuid4(), uuid4()
        control.usage[_address(coder.instance_id)] = _answer(_used()).model_copy(
            update={
                "runs": [
                    _tokens(shared, input_tokens=100, cost=0.5, claude=1000),
                    _tokens(solo, input_tokens=10, cost=None),
                ]
            }
        )
        control.usage[_address(reviewer.instance_id)] = _answer(_used()).model_copy(
            update={"runs": [_tokens(shared, input_tokens=50, cost=0.25)]}
        )

        summary = await hub_client(hub, {Scope.HUB_READ}).call(STATS_SUMMARY, StatsGetCommand())

        assert not isinstance(summary, ErrorEnvelope)
        assert summary.runs == {
            coder.instance_id: RunTotals(runs=2, tokens=1321, cost=0.5),
            reviewer.instance_id: RunTotals(runs=1, tokens=55, cost=0.25),
        }
        assert summary.run_total == RunTotals(runs=2, tokens=1376, cost=0.75)
        assert summary.skipped == [stopped.instance_id]

    asyncio.run(scenario())


def test_the_summary_prices_no_run_when_no_instance_priced_one():
    counted = uuid4()

    summary = summed_usage(
        {
            counted: _answer(_used()).model_copy(
                update={"runs": [_tokens(uuid4(), input_tokens=10, cost=None)]}
            ),
            uuid4(): Uncounted.UNREACHABLE,
        }
    )

    assert summary.runs == {counted: RunTotals(runs=1, tokens=11, cost=None)}
    assert summary.run_total == RunTotals(runs=1, tokens=11, cost=None)


def test_the_summary_counts_a_core_without_run_tokens_as_outdated():
    counted, older = uuid4(), uuid4()

    summary = summed_usage(
        {
            counted: _answer(_used()),
            older: StatsGetResult.model_validate(_answer(_used()).model_dump(exclude={"runs"})),
        }
    )

    assert summary.outdated == [older]
    assert list(summary.runs) == [counted]
