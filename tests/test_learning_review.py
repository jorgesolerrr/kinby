import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Self
from uuid import UUID, uuid4

from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.tools import StructuredTool

from kinby.contracts import (
    CompletionOutcome,
    Event,
    FactoryRunOrigin,
    FactoryRunStatus,
    MemoryRecalled,
    NodeId,
    Origin,
    Payload,
    RoutineListResult,
    RoutineName,
    RoutineOrigin,
    RoutineSummary,
    RoutineTrigger,
    RunStop,
    RunStopped,
    StepAttempt,
    StepEnding,
    ToolResult,
    TurnCompleted,
    TurnRated,
    TurnStarted,
    TurnVerdict,
    UserOrigin,
    is_turn_closing,
)
from kinby.core.events import EventLog
from kinby.core.threads import ThreadStore
from kinby.core.turn_runner import LangGraphRunner
from kinby.core.turns import Turns
from kinby.instance import Instance, init_instance, load_instance
from kinby.instance.init import DEFAULT_LEARNING_REVIEW_LENS
from kinby.memory import GraphStore
from kinby.memory.facade import Episode, Fact, RecappedRun, RecappedTurn, new_node_id
from kinby.memory.learning_review import FACT_LIMIT, MATCH_LIMIT, RECALLED_LIMIT, WORK_LIMIT
from kinby.plugins.routines import load_routine
from tests.helpers import events_only
from tests.test_consolidation import fact
from tests.test_routines import RoutineModel, fire, instance_at, no_recap, routine_file
from tests.test_scheduler import FakeClock, call, runtime

_LENS = "Look for lessons the instance keeps forgetting."
_REPORT = "Dream report: one repeated mistake."
#: A Sunday. The week under review runs from the Sunday before through Saturday.
_TODAY = date(2026, 9, 6)
_IN_THE_WEEK = datetime(2026, 9, 2, 10, tzinfo=UTC)
_BEFORE_THE_WEEK = datetime(2026, 8, 25, 10, tzinfo=UTC)


class ReviewingModel:
    """End the turn with the dream report."""

    def __init__(self) -> None:
        self.messages: list[list[BaseMessage]] = []
        self.tools: list[str] = []

    def bind_tools(self, tools: Sequence[StructuredTool]) -> Self:
        self.tools = [tool.name for tool in tools]
        return self

    @property
    def wake(self) -> str:
        return str(self.messages[0][-1].content)

    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        self.messages.append(list(messages))
        usage = {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}
        yield AIMessageChunk(content=_REPORT, usage_metadata=usage)


def review_stage(instance: Instance) -> None:
    routine_file(
        instance,
        "description: Review the week's learning\nrun: learning_review",
        _LENS,
        name="review",
    )


def record(instance: Instance, at: datetime, thread_id: UUID, *payloads: Payload) -> UUID:
    """Append *payloads* as one turn of *thread_id* at *at*, and return the turn."""
    log = EventLog(instance.manifest.state_dir, clock=FakeClock(at))
    turn_id = uuid4()

    async def append() -> None:
        for payload in payloads:
            await log.append(thread_id, turn_id, payload)

    asyncio.run(append())
    return turn_id


def work_turn(
    instance: Instance,
    message: str,
    *payloads: Payload,
    at: datetime = _IN_THE_WEEK,
    origin: Origin | None = None,
) -> tuple[UUID, UUID]:
    """A closed turn on a new thread, with *payloads* between its start and its close."""
    thread_id = uuid4()
    turn_id = record(
        instance,
        at,
        thread_id,
        TurnStarted(message=message, model="openai:gpt-5", origin=origin or UserOrigin()),
        *payloads,
        TurnCompleted(input_tokens=4, output_tokens=2),
    )
    return thread_id, turn_id


def failed_tool(output: str) -> ToolResult:
    return ToolResult(call_id=str(uuid4()), name="bash", output=output, error=True)


def learned_on(instance: Instance, day: date, description: str, subject: str) -> NodeId:
    return GraphStore(instance.path).remember(
        Fact(
            node=new_node_id(day, description),
            date=day,
            description=description,
            subjects=(subject,),
            body=f"{description}.",
            thread=None,
        )
    )


def rated(verdict: TurnVerdict, reason: str | None = None) -> TurnRated:
    return TurnRated(verdict=verdict, reason=reason)


def turn_episode(
    instance: Instance, thread_id: UUID, turn_id: UUID, description: str, subject: str
) -> NodeId:
    return GraphStore(instance.path).remember(
        Episode(
            node=new_node_id(_IN_THE_WEEK.date(), description),
            date=_IN_THE_WEEK.date(),
            description=description,
            subjects=(subject,),
            body=f"## What happened\n{description}.",
            recaps=RecappedTurn(thread_id, turn_id),
            tools=("bash",),
        )
    )


def run_episode(
    instance: Instance,
    run_id: UUID,
    description: str,
    subject: str,
    *,
    body: str | None = None,
) -> NodeId:
    return GraphStore(instance.path).remember(
        Episode(
            node=new_node_id(_IN_THE_WEEK.date(), description),
            date=_IN_THE_WEEK.date(),
            description=description,
            subjects=(subject,),
            body=body if body is not None else f"## What happened\n{description}.",
            recaps=RecappedRun(run_id, 1),
            tools=(),
        )
    )


def attempt(step: str, number: int, summary: str) -> StepAttempt:
    return StepAttempt(
        step=step,
        attempt=number,
        ending=StepEnding.CLEAN,
        outcome=None,
        values={},
        summary=summary,
        started_at=_IN_THE_WEEK,
        ended_at=_IN_THE_WEEK,
    )


def factory_run(
    instance: Instance,
    *attempts: StepAttempt,
    recalled: NodeId | None = None,
    workbench: str | None = None,
) -> UUID:
    """A run that stopped as done in the week after *attempts*, whose coding session may have
    recalled a fact."""
    run_id = uuid4()
    work_turn(
        instance,
        "Plan the ticket.",
        origin=FactoryRunOrigin(factory="software", run_id=run_id, step="plan"),
    )
    if recalled is not None:
        record(
            instance,
            _IN_THE_WEEK,
            run_id,
            MemoryRecalled(nodes=(recalled,), step="implement", attempt=1),
        )
    stop = RunStop(
        run_id=run_id,
        factory="software",
        work_item={},
        status=FactoryRunStatus.DONE,
        generation=1,
        attempts=list(attempts),
        workbench=workbench,
    )
    record(instance, _IN_THE_WEEK, run_id, RunStopped(stop=stop))
    return run_id


def review(instance: Instance, model: ReviewingModel) -> list[Event]:
    """Fire the learning review on _TODAY until its turn closes."""

    async def scenario() -> list[Event]:
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        runner = LangGraphRunner(
            instance,
            event_log=log,
            model_factory=lambda _: model,
            clock=lambda: datetime.combine(_TODAY, time(), UTC),
        )
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        thread = store.create(None)
        subscription = events_only((await log.subscribe(thread.id)).items)
        await turns.wake(
            thread.id,
            "",
            RoutineOrigin(
                name=RoutineName("review"), trigger=RoutineTrigger.SCHEDULED, dreaming_stage=True
            ),
        )
        events: list[Event] = []
        async with asyncio.timeout(5):
            async for event in subscription:
                events.append(event)
                if is_turn_closing(event.payload):
                    break
        await subscription.aclose()
        return events

    return asyncio.run(scenario())


def completed(events: list[Event]) -> TurnCompleted:
    closing = events[-1].payload
    assert isinstance(closing, TurnCompleted)
    return closing


def test_a_week_with_nothing_gone_badly_is_no_work_with_no_model_call(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    work_turn(instance, "Deploy the site.", rated(TurnVerdict.GOOD))
    work_turn(instance, "Deploy the site.", failed_tool("denied"), at=_BEFORE_THE_WEEK)
    work_turn(
        instance,
        "Consolidate.",
        failed_tool("denied"),
        origin=RoutineOrigin(
            name=RoutineName("consolidation"),
            trigger=RoutineTrigger.SCHEDULED,
            dreaming_stage=True,
        ),
    )
    factory_run(instance, attempt("plan", 1, "Planned."), attempt("implement", 1, "Built."))
    model = ReviewingModel()

    events = review(instance, model)

    assert model.messages == []
    assert completed(events).outcome is CompletionOutcome.NO_WORK
    assert completed(events).input_tokens == completed(events).output_tokens == 0


def test_the_frame_holds_only_the_bad_turns_and_runs_with_their_facts_and_recalls(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    deploys = fact(instance, "Deploys need the staging key", ("deploys",))
    invoices = fact(instance, "Invoices go out on the first", ("invoicing",))
    reviews = fact(instance, "Run the linter before review", ("reviews",))
    unrelated = fact(instance, "The user drinks tea", ("tea",))
    failed_thread, failed_turn = work_turn(
        instance, "Deploy the site.", failed_tool("permission denied: staging")
    )
    turn_episode(instance, failed_thread, failed_turn, "Deployed without the key", "deploys")
    rated_thread, rated_turn = work_turn(
        instance,
        "Send the invoices.",
        MemoryRecalled(nodes=(invoices,)),
        rated(TurnVerdict.BAD, "Sent them on the fifth."),
    )
    clean_thread, clean_turn = work_turn(instance, "Book a dentist.")
    sent_back = factory_run(
        instance,
        attempt("implement", 1, "Built it."),
        attempt("review", 1, "The linter fails."),
        attempt("implement", 2, "Fixed the lint."),
        recalled=reviews,
    )
    run_episode(instance, sent_back, "Review sent the change back for lint", "reviews")
    clean_run = factory_run(instance, attempt("implement", 1, "Built it."))
    model = ReviewingModel()

    events = review(instance, model)

    assert completed(events).outcome is CompletionOutcome.WORK
    assert _LENS in model.wake
    for bad in (failed_thread, failed_turn, rated_thread, rated_turn, sent_back):
        assert str(bad) in model.wake
    assert "permission denied: staging" in model.wake
    assert "Sent them on the fifth." in model.wake
    assert "The linter fails." in model.wake
    assert deploys in model.wake
    assert invoices in model.wake
    assert reviews in model.wake
    for clean in (clean_thread, clean_turn, clean_run, unrelated):
        assert str(clean) not in model.wake
    assert "repeated mistake" in model.wake
    assert "ignored lesson" in model.wake


def test_the_frame_names_each_bad_run_with_its_workbench(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    sent_back = factory_run(
        instance,
        attempt("implement", 1, "Built it."),
        attempt("implement", 2, "Fixed the lint."),
        workbench="cec-backend",
    )
    model = ReviewingModel()

    review(instance, model)

    assert str(sent_back) in model.wake
    assert '"workbench": "cec-backend"' in model.wake
    assert "the run by its run id and its workbench" in model.wake


def test_a_bad_run_matches_its_workbench_facts_and_the_unmarked_only(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    graph = GraphStore(instance.path)
    marked = {
        workbench: graph.remember(
            Fact(
                node=new_node_id(date(2026, 9, 1), f"Install lesson on {workbench}"),
                date=date(2026, 9, 1),
                description=f"Install lesson on {workbench}",
                subjects=("install",),
                body="Install before the checks.",
                thread=None,
                workbench=workbench,
            )
        )
        for workbench in ("landing", "cec-backend", None)
    }
    sent_back = factory_run(
        instance,
        attempt("implement", 1, "Built it."),
        attempt("implement", 2, "Installed first."),
        workbench="landing",
    )
    run_episode(instance, sent_back, "The checks ran before the install", "install")
    model = ReviewingModel()

    review(instance, model)

    assert marked["landing"] in model.wake
    assert marked[None] in model.wake
    assert marked["cec-backend"] not in model.wake


def test_a_bad_workbench_run_names_the_fact_its_step_opened_through_its_owner(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    lesson = fact(instance, "Install before the checks", ("install",))
    run_id = uuid4()

    async def opened() -> None:
        dispatcher = runtime(instance, FakeClock(_IN_THE_WEEK))
        await call(
            dispatcher,
            "memory.open",
            node=lesson,
            workbench="landing",
            run_id=str(run_id),
            step="implement",
            attempt=1,
        )

    asyncio.run(opened())
    stop = RunStop(
        run_id=run_id,
        factory="software",
        work_item={},
        status=FactoryRunStatus.DONE,
        generation=1,
        attempts=[attempt("implement", 1, "Built it."), attempt("implement", 2, "Installed.")],
        workbench="landing",
    )
    record(instance, _IN_THE_WEEK, run_id, RunStopped(stop=stop))
    model = ReviewingModel()

    review(instance, model)

    assert str(run_id) in model.wake
    assert lesson in model.wake


def test_the_stage_is_offered_no_write_tool_and_writes_nothing(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    fact(instance, "Deploys need the staging key", ("deploys",))
    work_turn(instance, "Deploy the site.", failed_tool("permission denied"))
    before = GraphStore(instance.path).nodes()
    model = ReviewingModel()

    review(instance, model)

    assert "memory_search" in model.tools
    assert not {"remember", "forget", "skill_write", "routine_write", "consolidate"} & set(
        model.tools
    )
    assert GraphStore(instance.path).nodes() == before


def test_a_new_instance_ships_a_weekly_learning_review_after_reflection(tmp_path: Path) -> None:
    async def scenario() -> tuple[RoutineSummary, RoutineSummary]:
        instance = load_instance(init_instance(tmp_path / "alice", model="openai:gpt-5"))
        clock = FakeClock(datetime(2026, 9, 3, 12, tzinfo=UTC))
        listed = await call(runtime(instance, clock), "routine.list")
        assert isinstance(listed, RoutineListResult)
        assert listed.warnings == ()
        stages = {routine.name: routine for routine in listed.routines}
        return stages[RoutineName("reflection")], stages[RoutineName("learning-review")]

    reflection, stage = asyncio.run(scenario())

    assert stage.enabled
    assert reflection.next_run is not None
    assert stage.next_run is not None
    assert reflection.next_run < stage.next_run < datetime(2026, 9, 7, tzinfo=UTC)
    instance = load_instance(tmp_path / "alice")
    routine = load_routine(instance, RoutineName("learning-review"))
    assert routine is not None
    assert routine.is_dreaming_stage
    assert routine.budgets.tokens is None
    assert routine.prompt.strip() == DEFAULT_LEARNING_REVIEW_LENS


def test_a_fact_learned_on_or_after_the_day_of_the_work_does_not_match_it(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    before = learned_on(instance, date(2026, 9, 1), "Deploys need the staging key", "deploys")
    same_day = learned_on(instance, _IN_THE_WEEK.date(), "Deploys run from main", "deploys")
    later = learned_on(instance, date(2026, 9, 3), "Deploys need a tag", "deploys")
    thread_id, turn_id = work_turn(instance, "Deploy the site.", failed_tool("denied"))
    turn_episode(instance, thread_id, turn_id, "Deployed without the key", "deploys")
    model = ReviewingModel()

    review(instance, model)

    assert before in model.wake
    assert same_day not in model.wake
    assert later not in model.wake


def test_an_instance_tool_named_review_still_runs_as_a_routine_code_step(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    routine_file(instance, "description: Review pull requests\nrun: review")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "review.py").write_text('''from kinby.plugins import tool
@tool(write=False)
def review() -> str:
    """Review the open pull requests."""
    return "Two pull requests wait on review"
''')
    model = RoutineModel()

    asyncio.run(fire(instance, model))

    assert "Two pull requests wait on review" in str(model.messages[0][-1].content)


def _framed(events: list[Event]) -> Any:
    return json.loads(
        next(
            event.payload.output
            for event in events
            if isinstance(event.payload, ToolResult) and event.payload.name == "learning_review"
        )
    )


def test_shared_facts_appear_once_at_top_level_and_attempts_omit_values(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    body = "Check every sibling call site before publishing."
    lesson = GraphStore(instance.path).remember(
        Fact(
            node=new_node_id(date(2026, 9, 1), "Sibling lesson"),
            date=date(2026, 9, 1),
            description="Sibling lesson",
            subjects=("reviews",),
            body=body,
            thread=None,
        )
    )
    long_summary = ("x" * 2_000) + "FINAL_REASON"
    long_episode_body = "## What happened\n" + ("y" * 5_000)
    payload_attempt = StepAttempt(
        step="implement",
        attempt=1,
        ending=StepEnding.CLEAN,
        outcome=None,
        values={"huge": "SECRET_PAYLOAD_SHOULD_NOT_BE_FRAMED"},
        summary=long_summary,
        started_at=_IN_THE_WEEK,
        ended_at=_IN_THE_WEEK,
    )
    for _ in range(3):
        run_id = factory_run(
            instance,
            payload_attempt,
            attempt("implement", 2, "Retried."),
            recalled=lesson,
        )
        run_episode(instance, run_id, "Missed a sibling site", "reviews", body=long_episode_body)
    model = ReviewingModel()

    events = review(instance, model)
    frame = _framed(events)

    assert len(frame["runs"]) == 3
    assert [entry["node"] for entry in frame["facts"]] == [lesson]
    assert model.wake.count(body) == 1
    for run in frame["runs"]:
        assert run["matching_facts"] == [lesson]
        assert run["recalled_facts"] == [lesson]
        assert len(run["episodes"]) == 1
        assert len(run["episodes"][0]["body"]) <= 4_000
        first = run["attempts"][0]
        assert "values" not in first
        assert first["summary"].endswith("FINAL_REASON")
        assert len(first["summary"]) <= 1_000
    assert "SECRET_PAYLOAD_SHOULD_NOT_BE_FRAMED" not in model.wake


def test_a_busy_week_caps_runs_matches_recalls_and_facts_without_dangling_ids(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    graph = GraphStore(instance.path)
    # Create more facts than FACT_LIMIT across shared subjects.
    created: list[NodeId] = []
    for index in range(FACT_LIMIT + 10):
        day = date(2026, 8, 1) + timedelta(days=index % 25)
        subjects = ("alpha", "beta") if index < 5 else ("alpha",)
        created.append(
            graph.remember(
                Fact(
                    node=new_node_id(day, f"Lesson {index}"),
                    date=day,
                    description=f"Lesson {index}",
                    subjects=subjects,
                    body=f"Body for lesson {index}.",
                    thread=None,
                )
            )
        )
    # Create more bad runs than WORK_LIMIT, rotating recalled slices so more than FACT_LIMIT
    # unique facts are referenced across the framed runs.
    recalled_by_run: dict[str, tuple[NodeId, ...]] = {}
    for index in range(WORK_LIMIT + 5):
        at = _IN_THE_WEEK + timedelta(minutes=index)
        run_id = uuid4()
        offset = (index * 3) % len(created)
        recalled_slice = tuple(
            created[(offset + step) % len(created)] for step in range(RECALLED_LIMIT + 5)
        )
        recalled_by_run[str(run_id)] = recalled_slice
        record(
            instance,
            at,
            run_id,
            MemoryRecalled(nodes=recalled_slice, step="implement", attempt=1),
            RunStopped(
                stop=RunStop(
                    run_id=run_id,
                    factory="software",
                    work_item={},
                    status=FactoryRunStatus.DONE,
                    generation=1,
                    attempts=[
                        StepAttempt(
                            step="implement",
                            attempt=1,
                            ending=StepEnding.CLEAN,
                            outcome=None,
                            values={},
                            summary="First.",
                            started_at=at,
                            ended_at=at,
                        ),
                        StepAttempt(
                            step="implement",
                            attempt=2,
                            ending=StepEnding.CLEAN,
                            outcome=None,
                            values={},
                            summary="Second.",
                            started_at=at,
                            ended_at=at,
                        ),
                    ],
                    workbench=None,
                )
            ),
        )
        graph.remember(
            Episode(
                node=new_node_id(at.date(), f"Run {index} failed"),
                date=at.date(),
                description=f"Run {index} failed",
                subjects=("alpha", "beta"),
                body="## What happened\nRetried.",
                recaps=RecappedRun(run_id, 1),
                tools=(),
            )
        )
    model = ReviewingModel()

    events = review(instance, model)
    frame = _framed(events)

    assert len(frame["runs"]) == WORK_LIMIT
    assert len(frame["facts"]) == FACT_LIMIT
    fact_ids = {entry["node"] for entry in frame["facts"]}
    dropped = set(created) - fact_ids
    assert len(dropped) == len(created) - FACT_LIMIT
    pruned_referenced = False
    for run in frame["runs"]:
        assert len(run["matching_facts"]) <= MATCH_LIMIT
        assert len(run["recalled_facts"]) <= RECALLED_LIMIT
        assert set(run["matching_facts"]) <= fact_ids
        assert set(run["recalled_facts"]) <= fact_ids
        if set(recalled_by_run[run["run"]]) & dropped:
            pruned_referenced = True
            assert not (set(run["matching_facts"]) & dropped)
            assert not (set(run["recalled_facts"]) & dropped)
        # Multi-subject facts rank ahead of single-subject ones.
        for multi in created[:5]:
            assert multi in run["matching_facts"]
    assert pruned_referenced
    assert any(len(run["recalled_facts"]) < RECALLED_LIMIT for run in frame["runs"])


def test_recalled_facts_preserves_matched_facts_recalled_past_the_limit(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    review_stage(instance)
    day = date(2026, 9, 1)
    unrelated = tuple(
        learned_on(instance, day, f"Unrelated lesson {index}", "other")
        for index in range(RECALLED_LIMIT + 4)
    )
    late_match = learned_on(instance, day, "Deploys need the staging key", "deploys")
    recalled_nodes = (*unrelated, late_match)
    assert len(recalled_nodes) == RECALLED_LIMIT + 5

    run_id = uuid4()
    record(
        instance,
        _IN_THE_WEEK,
        run_id,
        MemoryRecalled(nodes=recalled_nodes, step="implement", attempt=1),
        RunStopped(
            stop=RunStop(
                run_id=run_id,
                factory="software",
                work_item={},
                status=FactoryRunStatus.DONE,
                generation=1,
                attempts=[
                    attempt("implement", 1, "First."),
                    attempt("implement", 2, "Second."),
                ],
                workbench=None,
            )
        ),
    )
    run_episode(instance, run_id, "Deploy failed without key", "deploys")
    thread_id, turn_id = work_turn(
        instance,
        "Deploy the site.",
        MemoryRecalled(nodes=recalled_nodes),
        failed_tool("permission denied: staging"),
    )
    turn_episode(instance, thread_id, turn_id, "Turn deploy failed without key", "deploys")
    model = ReviewingModel()

    events = review(instance, model)
    frame = _framed(events)

    assert len(frame["runs"]) == 1
    assert len(frame["turns"]) == 1
    expected_recalled = [late_match, *unrelated[: RECALLED_LIMIT - 1]]
    for item in (frame["runs"][0], frame["turns"][0]):
        assert item["matching_facts"] == [late_match]
        assert late_match in item["recalled_facts"]
        assert len(item["recalled_facts"]) == RECALLED_LIMIT
        assert item["recalled_facts"] == expected_recalled
