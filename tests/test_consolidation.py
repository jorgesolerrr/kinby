import asyncio
import json
import random
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.tools import StructuredTool

from kinby.contracts import (
    ApprovalRequested,
    CompletionOutcome,
    Event,
    MemoryConsolidated,
    MemoryRecapped,
    PermissionMode,
    RoutineListResult,
    RoutineName,
    RoutineOrigin,
    RoutineSummary,
    RoutineTrigger,
    ThreadTurnInterruptCommand,
    ToolCall,
    ToolResult,
    TurnCompleted,
    TurnStarted,
    UserOrigin,
    is_turn_closing,
)
from kinby.core.events import EventLog
from kinby.core.threads import ThreadStore
from kinby.core.turn_runner import LangGraphRunner
from kinby.core.turns import ClosedTurnHook, Turns
from kinby.instance import Instance, init_instance, load_instance
from kinby.instance.init import DEFAULT_CONSOLIDATION_LENS
from kinby.memory import (
    Episode,
    Fact,
    GraphStore,
    MemoryNode,
    NodeId,
    RecapDraft,
    RecappedRun,
    RecappedTurn,
    RecapWriter,
)
from kinby.memory.facade import new_node_id
from kinby.memory.graph import NodeNotFound
from kinby.plugins.routines import load_routine
from tests.helpers import events_only
from tests.test_recap import ScriptedRecapModel
from tests.test_routines import instance_at, no_recap, routine_file, unused_recap
from tests.test_scheduler import FakeClock, call, runtime
from tests.test_standing_facts import _LABEL as STANDING_LABEL
from tests.test_standing_facts import _Instance as StandingInstance

_LENS = "Look for lessons the episodes repeat."
_DAY = date(2026, 9, 1)
_STAGE = RoutineOrigin(
    name=RoutineName("consolidation"), trigger=RoutineTrigger.SCHEDULED, dreaming_stage=True
)


class ConsolidatingModel:
    """Call consolidate *calls* times in one response with *facts*, then end the turn."""

    def __init__(self, facts: list[dict[str, object]] | None = None, *, calls: int = 1) -> None:
        self.facts = facts or []
        self.calls = calls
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
        if len(self.messages) == 1:
            yield AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "id": f"consolidate-{uuid4()}",
                        "name": "consolidate",
                        "args": {"facts": self.facts},
                        "type": "tool_call",
                    }
                    for _ in range(self.calls)
                ],
                usage_metadata=usage,
            )
        else:
            yield AIMessageChunk(content="Consolidated.", usage_metadata=usage)


def consolidation_stage(instance: Instance, mode: str = "full-access") -> None:
    routine_file(
        instance,
        f"description: Consolidate episodes\nrun: consolidate\nmode: {mode}",
        _LENS,
        name="consolidation",
    )


def episode(
    instance: Instance,
    description: str,
    recorded_on: date = _DAY,
    subjects: tuple[str, ...] = ("billing",),
    workbench: str | None = None,
    *,
    statements: tuple[str, ...] = (),
    recaps: RecappedTurn | RecappedRun | None = None,
) -> NodeId:
    return GraphStore(instance.path).remember(
        Episode(
            node=new_node_id(recorded_on, description),
            date=recorded_on,
            description=description,
            subjects=subjects,
            body=f"## What happened\n{description}.",
            recaps=recaps or RecappedTurn(uuid4(), uuid4()),
            tools=(),
            workbench=workbench,
            statements=statements,
        )
    )


def fact(
    instance: Instance,
    description: str,
    subjects: tuple[str, ...],
    sources: tuple[NodeId, ...] = (),
    supersedes: tuple[NodeId, ...] = (),
    *,
    learned_on: date = _DAY,
    workbench: str | None = None,
) -> NodeId:
    return GraphStore(instance.path).remember(
        Fact(
            node=new_node_id(learned_on, description),
            date=learned_on,
            description=description,
            subjects=subjects,
            body=f"{description}.",
            thread=None,
            sources=sources,
            workbench=workbench,
            supersedes=supersedes,
        )
    )


def learned(
    description: str,
    *sources: NodeId,
    supersedes: tuple[NodeId, ...] = (),
    quote: str | None = None,
) -> dict[str, object]:
    written: dict[str, object] = {
        "description": description,
        "subjects": ["billing"],
        "body": f"{description}.",
        "sources": list(sources),
        "supersedes": list(supersedes),
    }
    if quote is not None:
        written["quote"] = quote
    return written


async def _fire(
    instance: Instance,
    model: ConsolidatingModel,
    after_turn: ClosedTurnHook = no_recap,
    asked: list[str] | None = None,
) -> list[Event]:
    """Fire the stage on *model*, adding each model name the runner asks for to *asked*."""
    log = EventLog(instance.manifest.state_dir)
    store = ThreadStore(instance.manifest.state_dir)
    asked = [] if asked is None else asked

    def model_factory(name: str) -> ConsolidatingModel:
        asked.append(name)
        return model

    runner = LangGraphRunner(
        instance,
        event_log=log,
        model_factory=model_factory,
        clock=lambda: datetime.combine(_DAY, time(), UTC),
    )
    turns = Turns(
        store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, after_turn
    )
    thread = store.create(None)
    await turns.wake(
        thread.id,
        "",
        _STAGE,
    )
    subscription = events_only((await log.subscribe(thread.id)).items)
    events: list[Event] = []
    async with asyncio.timeout(5):
        async for event in subscription:
            events.append(event)
            if is_turn_closing(event.payload):
                break
    await subscription.aclose()
    return events


def fire(instance: Instance, model: ConsolidatingModel) -> list[Event]:
    return asyncio.run(_fire(instance, model))


def consolidated(events: list[Event]) -> list[MemoryConsolidated]:
    return [event.payload for event in events if isinstance(event.payload, MemoryConsolidated)]


def framed(events: list[Event]) -> Any:
    """The frame the stage's code step handed the model."""
    return json.loads(
        next(
            event.payload.output
            for event in events
            if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
        )
    )


def completed(events: list[Event]) -> TurnCompleted:
    closing = events[-1].payload
    assert isinstance(closing, TurnCompleted)
    return closing


def test_a_firing_with_no_uncovered_episodes_is_no_work_at_zero_tokens(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    fact(instance, "Invoices go out on the first", ("billing",))
    model = ConsolidatingModel()

    events = fire(instance, model)

    assert model.messages == []
    assert completed(events).outcome is CompletionOutcome.NO_WORK
    assert completed(events).input_tokens == completed(events).output_tokens == 0
    assert consolidated(events) == []


@pytest.mark.parametrize(
    ("frontmatter", "model"),
    [
        ("", "custom:unpriced"),
        ("\nmodel: anthropic:claude-haiku-4-5", "anthropic:claude-haiku-4-5"),
    ],
)
def test_consolidation_runs_on_the_recap_model_unless_it_names_its_own(
    tmp_path: Path, frontmatter: str, model: str
) -> None:
    instance = instance_at(tmp_path)
    routine_file(
        instance,
        f"description: Consolidate episodes\nrun: consolidate\nmode: full-access{frontmatter}",
        _LENS,
        name="consolidation",
    )
    episode(instance, "Sent the invoices late on Monday")
    asked: list[str] = []

    events = asyncio.run(_fire(instance, ConsolidatingModel(), asked=asked))

    assert completed(events).outcome is CompletionOutcome.WORK
    assert asked == [model]
    assert isinstance(events[0].payload, TurnStarted)
    assert events[0].payload.model == model


def test_a_consolidation_writes_cited_facts_and_covers_the_whole_batch(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday")
    thursday = episode(instance, "Sent the invoices late on Thursday", _DAY + timedelta(days=3))
    unrelated = episode(instance, "Booked a dentist", subjects=("health",))
    model = ConsolidatingModel([learned("Invoices go out late", monday, thursday)])

    events = fire(instance, model)

    assert completed(events).outcome is CompletionOutcome.WORK
    [covering] = consolidated(events)
    assert covering.episodes == (monday, unrelated, thursday)
    [written] = covering.facts
    memory = GraphStore(instance.path)
    learned_fact = memory.open(written)
    assert isinstance(learned_fact, Fact)
    assert learned_fact.description == "Invoices go out late"
    assert learned_fact.subjects == ("billing",)
    assert learned_fact.sources == (monday, thursday)
    assert learned_fact.thread == events[0].thread_id
    assert [hit.node for hit in memory.recall("invoices")] == [written]
    assert completed(fire(instance, ConsolidatingModel())).outcome is CompletionOutcome.NO_WORK


@pytest.mark.parametrize(
    ("first", "second", "mark"),
    [
        ("cec-backend", "cec-backend", "cec-backend"),
        ("cec-backend", None, None),
        ("cec-backend", "landing", None),
        (None, None, None),
    ],
)
def test_a_fact_learned_from_one_workbenchs_episodes_carries_its_mark(
    tmp_path: Path, first: str | None, second: str | None, mark: str | None
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday", workbench=first)
    thursday = episode(
        instance, "Sent the invoices late on Thursday", _DAY + timedelta(days=3), workbench=second
    )

    events = fire(instance, ConsolidatingModel([learned("Invoices go out late", monday, thursday)]))

    [covering] = consolidated(events)
    [written] = covering.facts
    assert GraphStore(instance.path).open(written).workbench == mark


def test_the_frame_groups_the_batch_by_subject_with_the_facts_on_it(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    area = fact(instance, "Billing lives in the payments service", ("billing",), (old,))
    elsewhere = fact(instance, "The dentist is on Main Street", ("health",))
    new = episode(instance, "Billing retries failed cards")
    model = ConsolidatingModel([learned("Billing lives in payments and retries cards", old, new)])

    events = fire(instance, model)

    assert _LENS in model.wake
    assert new in model.wake
    assert area in model.wake
    assert old in model.wake
    assert elsewhere not in model.wake
    assert "consolidate" in model.tools
    [covering] = consolidated(events)
    assert covering.episodes == (new,)
    learned_fact = GraphStore(instance.path).open(covering.facts[0])
    assert isinstance(learned_fact, Fact)
    assert learned_fact.sources == (old, new)


class ChangingModel(ConsolidatingModel):
    """Run *change* once the frame is read, as a chat writing memory alongside the stage."""

    def __init__(self, facts: list[dict[str, object]], change: Callable[[], object]) -> None:
        super().__init__(facts)
        self.change = change

    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        if not self.messages:
            self.change()
        async for chunk in super().astream(messages):
            yield chunk


@pytest.mark.parametrize("change", ["rewritten", "forgotten"])
def test_a_fact_taking_the_place_of_a_fact_changed_after_the_frame_is_skipped(
    tmp_path: Path, change: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    area = fact(instance, "Billing lives in the payments service", ("billing",), (old,))
    new = episode(instance, "Billing retries failed cards")
    monday = episode(instance, "Sent the invoices late on Monday")
    thursday = episode(instance, "Sent the invoices late on Thursday", _DAY + timedelta(days=3))
    memory = GraphStore(instance.path)
    framed = memory.open(area)
    assert isinstance(framed, Fact)
    changes = {
        "rewritten": lambda: memory.remember(replace(framed, body="Billing moved to ledger.")),
        "forgotten": lambda: memory.forget(area, _DAY),
    }
    model = ChangingModel(
        [
            learned("Billing lives in payments and retries cards", old, new),
            learned("Invoices go out late", monday, thursday),
        ],
        changes[change],
    )

    events = fire(instance, model)

    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    assert not result.error
    assert area in result.output
    [covering] = consolidated(events)
    assert covering.episodes == (monday, thursday)
    [written] = covering.facts
    assert memory.open(written).description == "Invoices go out late"
    facts = [node for node in memory.nodes() if isinstance(node, Fact)]
    assert [node.node for node in facts] == [written] + ([area] if change == "rewritten" else [])
    if change == "rewritten":
        assert memory.open(area).body == "Billing moved to ledger."
    [offered] = consolidated(fire(instance, ConsolidatingModel()))
    assert offered.episodes == (new,)


def consolidate_result(events: list[Event]) -> ToolResult:
    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    return result


def test_a_fact_superseding_framed_facts_hides_them_and_leaves_their_files(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    area = fact(instance, "Billing lives in the payments service", ("billing",), (old,))
    area_file = (instance.path / "memory" / "graph" / f"{area}.md").read_text(encoding="utf-8")
    new = episode(instance, "Billing retries failed cards")
    again = episode(instance, "Billing retried the failed cards again")
    model = ConsolidatingModel(
        [learned("Billing lives in payments and retries cards", new, again, supersedes=(area,))]
    )

    [covering] = consolidated(fire(instance, model))

    memory = GraphStore(instance.path)
    [written] = covering.facts
    learned_fact = memory.open(written)
    assert isinstance(learned_fact, Fact)
    assert learned_fact.supersedes == (area,)
    assert (instance.path / "memory" / "graph" / f"{area}.md").read_text(
        encoding="utf-8"
    ) == area_file
    assert [fact.node for fact in memory.live_facts()] == [written]
    assert [hit.node for hit in memory.recall("billing")] == [written]
    episode(instance, "Billing sent a refund")
    later = ConsolidatingModel()
    fire(instance, later)
    assert written in later.wake
    assert area not in later.wake


@pytest.mark.parametrize(
    "target", ["fact off the subjects", "forgotten fact", "episode", "unknown"]
)
def test_superseding_a_fact_the_frame_holds_no_live_copy_of_is_refused(
    tmp_path: Path, target: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Sent the invoices late", _DAY - timedelta(days=30))
    gone = forgotten(instance, old)
    elsewhere = fact(instance, "The dentist is on Main Street", ("health",))
    monday = episode(instance, "Billing retried cards on Monday")
    thursday = episode(instance, "Billing retried cards on Thursday", _DAY + timedelta(days=3))
    superseded = {
        "fact off the subjects": elsewhere,
        "forgotten fact": gone,
        "episode": monday,
        "unknown": NodeId("2026-09-01-nothing-here"),
    }[target]
    memory = GraphStore(instance.path)
    before = memory.nodes()
    model = ConsolidatingModel(
        [learned("Billing retries cards", monday, thursday, supersedes=(superseded,))]
    )

    events = fire(instance, model)

    result = consolidate_result(events)
    assert result.error
    assert superseded in result.output
    assert consolidated(events) == []
    assert memory.nodes() == before


@pytest.mark.parametrize("change", ["rewritten", "forgotten", "superseded"])
def test_a_fact_superseding_a_fact_changed_after_the_frame_is_skipped(
    tmp_path: Path, change: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    area = fact(instance, "Billing lives in the payments service", ("billing",), (old,))
    new = episode(instance, "Billing retries failed cards")
    again = episode(instance, "Billing retried the failed cards again")
    monday = episode(instance, "Sent the invoices late on Monday")
    thursday = episode(instance, "Sent the invoices late on Thursday", _DAY + timedelta(days=3))
    memory = GraphStore(instance.path)
    framed = memory.open(area)
    assert isinstance(framed, Fact)
    changes = {
        "rewritten": lambda: memory.remember(replace(framed, body="Billing moved to ledger.")),
        "forgotten": lambda: memory.forget(area, _DAY),
        "superseded": lambda: fact(instance, "Billing moved", ("billing",), supersedes=(area,)),
    }
    model = ChangingModel(
        [
            learned("Billing lives in payments and retries cards", new, again, supersedes=(area,)),
            learned("Invoices go out late", monday, thursday),
        ],
        changes[change],
    )

    events = fire(instance, model)

    result = consolidate_result(events)
    assert not result.error
    assert area in result.output
    [covering] = consolidated(events)
    assert covering.episodes == (monday, thursday)
    [written] = covering.facts
    assert memory.open(written).description == "Invoices go out late"


def test_a_fact_from_one_episode_is_refused(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    lone = episode(instance, "Sent the invoices late on Monday")
    model = ConsolidatingModel([learned("Invoices go out late", lone, lone)])

    events = fire(instance, model)

    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    assert result.error
    assert "fewer than 2 episodes" in result.output
    assert "at least two episodes" in model.wake
    assert consolidated(events) == []
    assert [node.node for node in GraphStore(instance.path).nodes()] == [lone]


def test_a_lesson_repeated_on_a_later_night_cites_the_earlier_episode(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday", _DAY - timedelta(days=3))
    elsewhere = episode(
        instance, "Booked a dentist", _DAY - timedelta(days=3), subjects=("health",)
    )
    stale = episode(instance, "Sent the invoices late in May", _DAY - timedelta(days=100))
    fire(instance, ConsolidatingModel())
    cited = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=2))
    also = episode(instance, "Billing moved providers", _DAY - timedelta(days=2))
    fire(instance, ConsolidatingModel([learned("Billing lives at the new provider", cited, also)]))
    thursday = episode(instance, "Sent the invoices late on Thursday")
    model = ConsolidatingModel([learned("Invoices go out late", monday, thursday)])

    events = fire(instance, model)

    assert monday in model.wake
    assert elsewhere not in model.wake
    assert stale not in model.wake
    [covering] = consolidated(events)
    assert covering.episodes == (thursday,)
    learned_fact = GraphStore(instance.path).open(covering.facts[0])
    assert isinstance(learned_fact, Fact)
    assert learned_fact.sources == (monday, thursday)


def test_a_consolidated_fact_is_recalled_by_its_sources_terms(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Stopped the e2e test instance Pirate", subjects=("hub",))
    tuesday = episode(instance, "Stopped the e2e test instance Scratch", subjects=("hub",))
    model = ConsolidatingModel(
        [
            {
                "description": "Hub instance inventory and state",
                "subjects": ["Pirate", "Scratch"],
                "body": "Pirate and Scratch are stopped.",
                "sources": [monday, tuesday],
            }
        ]
    )

    [covering] = consolidated(fire(instance, model))

    assert [hit.node for hit in GraphStore(instance.path).recall("e2e stopped")] == list(
        covering.facts
    )


def test_a_batch_holds_the_twenty_oldest_and_the_next_firing_the_rest(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    days = list(range(30))
    random.Random(771).shuffle(days)
    by_day = {
        day: episode(instance, f"Episode of day {day}", _DAY + timedelta(days=day)) for day in days
    }
    oldest_first = [by_day[day] for day in range(30)]

    first = consolidated(fire(instance, ConsolidatingModel()))
    second = consolidated(fire(instance, ConsolidatingModel()))
    third = fire(instance, ConsolidatingModel())

    assert [covering.episodes for covering in first] == [tuple(oldest_first[:20])]
    assert [covering.episodes for covering in second] == [tuple(oldest_first[20:])]
    assert completed(third).outcome is CompletionOutcome.NO_WORK


def test_an_episode_recapped_late_with_an_older_date_is_still_offered(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    episode(instance, "Sent the invoices late")
    fire(instance, ConsolidatingModel())
    late = episode(instance, "Recapped at startup", _DAY - timedelta(days=5))
    model = ConsolidatingModel()

    events = fire(instance, model)

    assert late in model.wake
    assert [covering.episodes for covering in consolidated(events)] == [(late,)]


@pytest.mark.parametrize("cited", ["episode off the subjects", "fact", "unknown node", "no source"])
def test_a_refused_call_writes_nothing_and_covers_nothing(tmp_path: Path, cited: str) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    covered = episode(instance, "Booked a dentist", _DAY - timedelta(days=30), ("health",))
    fire(instance, ConsolidatingModel())
    known = fact(instance, "Billing lives in payments", ("billing",))
    monday = episode(instance, "Sent the invoices late on Monday")
    thursday = episode(instance, "Sent the invoices late on Thursday", _DAY + timedelta(days=3))
    outside = {
        "episode off the subjects": (covered,),
        "fact": (known,),
        "unknown node": (NodeId("2026-09-01-nothing-here"),),
        "no source": (),
    }[cited]
    memory = GraphStore(instance.path)
    before = memory.nodes()
    model = ConsolidatingModel(
        [
            learned("Invoices go out late", monday, thursday),
            learned("Billing is broken", monday, *outside),
        ]
    )

    events = fire(instance, model)

    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    assert result.error
    assert all(source in result.output for source in outside)
    assert consolidated(events) == []
    assert memory.nodes() == before
    retry = ConsolidatingModel()
    [covering] = consolidated(fire(instance, retry))
    assert covering.episodes == (monday, thursday)


_FORGOTTEN_ON = _DAY - timedelta(days=10)


def forgotten(instance: Instance, *sources: NodeId) -> NodeId:
    """Cover *sources*, learn a billing fact from them, then forget it on _FORGOTTEN_ON."""
    fire(instance, ConsolidatingModel())
    node = fact(instance, "Invoices go out late", ("billing",), sources)
    GraphStore(instance.path).forget(node, _FORGOTTEN_ON)
    return node


def test_the_frame_lists_the_forgotten_facts_on_the_batch_subjects(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Sent the invoices late", _DAY - timedelta(days=30))
    gone = forgotten(instance, old)
    elsewhere = fact(instance, "The dentist is on Main Street", ("health",))
    GraphStore(instance.path).forget(elsewhere, _FORGOTTEN_ON)
    episode(instance, "Billing retries failed cards")
    model = ConsolidatingModel()

    fire(instance, model)

    assert gone in model.wake
    assert old in model.wake
    assert "forgotten" in model.wake
    assert elsewhere not in model.wake


@pytest.mark.parametrize("workbench", [None, "cec-backend"])
def test_the_frame_holds_only_what_carries_the_workbench_of_the_batch(
    tmp_path: Path, workbench: str | None
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    marks = (None, "cec-backend", "landing")
    earlier = {
        mark: episode(instance, f"Billing ran on {mark}", _DAY - timedelta(days=30), workbench=mark)
        for mark in marks
    }
    fire(instance, ConsolidatingModel())
    facts = {
        mark: fact(instance, f"Billing lives on {mark}", ("billing",), workbench=mark)
        for mark in marks
    }
    gone = {
        mark: fact(instance, f"Billing was forgotten on {mark}", ("billing",), workbench=mark)
        for mark in marks
    }
    for node in gone.values():
        GraphStore(instance.path).forget(node, _FORGOTTEN_ON)
    new = episode(instance, "Billing retries failed cards", workbench=workbench)

    frame = framed(fire(instance, ConsolidatingModel()))

    assert frame["subjects"] == [
        {
            "subject": "billing",
            "workbench": workbench,
            "episodes": [new],
            "earlier": [earlier[workbench]],
            "facts": [facts[workbench]],
            "forgotten": [gone[workbench]],
        }
    ]
    assert [framed["node"] for framed in frame["earlier"]] == [earlier[workbench]]
    assert [framed["node"] for framed in frame["facts"]] == [facts[workbench]]
    assert [framed["node"] for framed in frame["forgotten"]] == [gone[workbench]]


def test_the_frame_holds_25_facts_sharing_the_most_subjects_then_the_newest(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    both = fact(
        instance,
        "Invoices bill on the first",
        ("billing", "invoices"),
        learned_on=_DAY - timedelta(days=60),
    )
    newest_first = [
        fact(instance, f"Billing fact {day}", ("billing",), learned_on=_DAY - timedelta(days=day))
        for day in range(30)
    ]
    episode(instance, "Sent the invoices late", subjects=("billing", "invoices"))

    frame = framed(fire(instance, ConsolidatingModel()))

    assert [framed["node"] for framed in frame["facts"]] == [both, *newest_first[:24]]


def test_the_frame_holds_20_earlier_episodes_sharing_the_most_subjects_then_the_newest(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    both = episode(
        instance,
        "Sent the invoices late in July",
        _DAY - timedelta(days=60),
        subjects=("billing", "invoices"),
    )
    newest_first = [
        episode(instance, f"Billing ran on day {day}", _DAY - timedelta(days=day + 1))
        for day in range(25)
    ]
    fire(instance, ConsolidatingModel())
    fire(instance, ConsolidatingModel())
    episode(instance, "Sent the invoices late", subjects=("billing", "invoices"))

    frame = framed(fire(instance, ConsolidatingModel()))

    assert [framed["node"] for framed in frame["earlier"]] == [both, *newest_first[:19]]


def test_the_frame_shows_earlier_episodes_without_their_bodies(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Moved billing to the new provider", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    episode(instance, "Billing retries failed cards")

    frame = framed(fire(instance, ConsolidatingModel()))

    assert frame["earlier"] == [
        {
            "node": old,
            "date": (_DAY - timedelta(days=30)).isoformat(),
            "description": "Moved billing to the new provider",
            "subjects": ["billing"],
        }
    ]
    assert [framed["body"] for framed in frame["episodes"]] == [
        "## What happened\nBilling retries failed cards."
    ]


@pytest.mark.parametrize("cited", ["all", "an episode before the forget"])
def test_relearning_a_forgotten_fact_from_its_sources_is_refused(
    tmp_path: Path, cited: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday", _DAY - timedelta(days=30))
    thursday = episode(instance, "Sent the invoices late on Thursday", _DAY - timedelta(days=27))
    forgotten(instance, monday, thursday)
    late = episode(instance, "Sent the invoices late again", _FORGOTTEN_ON - timedelta(days=1))
    new = episode(instance, "Billing retries failed cards")
    again = episode(instance, "Billing retried the failed cards again")
    memory = GraphStore(instance.path)
    before = memory.nodes()
    sources = {
        "all": (monday, thursday),
        "an episode before the forget": (monday, late),
    }[cited]
    model = ConsolidatingModel(
        [learned("Billing retries cards", new, again), learned("Invoices go out late", *sources)]
    )

    events = fire(instance, model)

    [result] = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    assert result.error
    assert "Invoices go out late" in result.output
    assert consolidated(events) == []
    assert memory.nodes() == before


def test_a_forgotten_fact_is_learned_again_from_an_episode_after_the_forget(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday", _DAY - timedelta(days=30))
    forgotten(instance, monday)
    again = episode(instance, "Sent the invoices late again")
    model = ConsolidatingModel([learned("Invoices go out late", monday, again)])

    events = fire(instance, model)

    [covering] = consolidated(events)
    assert covering.episodes == (again,)
    learned_fact = GraphStore(instance.path).open(covering.facts[0])
    assert isinstance(learned_fact, Fact)
    assert learned_fact.sources == (monday, again)


def test_consolidate_is_offered_only_on_a_stage_turn(tmp_path: Path) -> None:
    async def scenario() -> list[str]:
        instance = instance_at(tmp_path)
        model = ConsolidatingModel()
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        await turns.wake(store.create(None).id, "Hello", UserOrigin())
        await turns.wait_idle()
        return model.tools

    tools = asyncio.run(scenario())

    assert "remember" in tools
    assert "consolidate" not in tools


def test_a_stage_turn_writes_no_episode(tmp_path: Path) -> None:
    async def scenario() -> list[Event]:
        instance = instance_at(tmp_path)
        consolidation_stage(instance)
        monday = episode(instance, "Sent the invoices late on Monday")
        tuesday = episode(instance, "Sent the invoices late on Tuesday")
        log = EventLog(instance.manifest.state_dir)
        writer = RecapWriter(log, GraphStore(instance.path), instance, model_factory=unused_recap)
        model = ConsolidatingModel([learned("Invoices go out late", monday, tuesday)])
        events = await _fire(instance, model, writer.schedule)
        await writer.drain()
        return EventLog(instance.manifest.state_dir).thread_events(events[0].thread_id)

    stored = asyncio.run(scenario())

    markers = [event.payload for event in stored if isinstance(event.payload, MemoryRecapped)]
    assert len(markers) == 1
    assert markers[0].node is None
    assert markers[0].total == 0
    graph = GraphStore(instance_at(tmp_path).path).nodes()
    assert sorted(type(node).__name__ for node in graph) == ["Episode", "Episode", "Fact"]


@pytest.mark.parametrize("stage", [True, False])
def test_a_recap_caught_up_late_reads_the_stage_from_the_turn(tmp_path: Path, stage: bool) -> None:
    """The routine file changed between the turn and its recap: the turn's origin decides."""
    instance = instance_at(tmp_path)
    if stage:
        routine_file(instance, "description: Digest the week", name="consolidation")
    else:
        consolidation_stage(instance)
    draft = RecapDraft(
        keep=True,
        description="Digested the week",
        subjects=("week",),
        statements=(),
        happened="Read the week's notes.",
        decided="Nothing.",
        retrospective="Nothing.",
    )
    model = ScriptedRecapModel(draft, input_tokens=3, output_tokens=2)

    async def scenario() -> MemoryRecapped:
        log = EventLog(instance.manifest.state_dir)
        thread_id, turn_id = uuid4(), uuid4()
        origin = _STAGE.model_copy(update={"dreaming_stage": stage})
        await log.append(thread_id, turn_id, TurnStarted(message="", model="m", origin=origin))
        await log.append(thread_id, turn_id, TurnCompleted(input_tokens=1, output_tokens=1))
        graph = GraphStore(instance.path)
        writer = RecapWriter(log, graph, instance, model_factory=lambda _: model)
        await writer.catch_up()
        await writer.drain()
        stored = log.thread_events(thread_id)
        [marker] = [event.payload for event in stored if isinstance(event.payload, MemoryRecapped)]
        return marker

    marker = asyncio.run(scenario())

    assert (marker.node is None) is stage
    assert bool(model.calls) is not stage


def test_a_firing_prunes_old_covered_episodes_no_live_fact_cites(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = _DAY - timedelta(days=100)
    uncited = episode(instance, "Sent the invoices late", old)
    cited = episode(instance, "Moved billing to the new provider", old)
    cited_by_forgotten = episode(instance, "Retried the failed cards", old)
    cited_by_superseded = episode(instance, "Refunded a customer", old)
    recent = episode(instance, "Billing retries failed cards", _DAY - timedelta(days=30))
    fire(instance, ConsolidatingModel())
    area = fact(instance, "Billing lives in payments", ("billing",), (cited,))
    GraphStore(instance.path).forget(
        fact(instance, "Cards are retried", ("billing",), (cited_by_forgotten,)), _FORGOTTEN_ON
    )
    refunds = fact(instance, "Refunds go by card", ("billing",), (cited_by_superseded,))
    fact(instance, "Billing lives in payments and refunds", ("billing",), (cited,), (area, refunds))
    uncovered = episode(instance, "Billed a new customer", old)

    events = fire(instance, ConsolidatingModel())

    memory = GraphStore(instance.path)
    episodes = {node.node for node in memory.nodes() if isinstance(node, Episode)}
    assert episodes == {cited, recent, uncovered}
    for pruned in (uncited, cited_by_forgotten, cited_by_superseded):
        with pytest.raises(NodeNotFound, match="was not found"):
            memory.open(pruned)
    assert [covering.episodes for covering in consolidated(events)] == [(uncovered,)]


def test_pruning_runs_on_a_firing_with_no_work(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    episode(instance, "Sent the invoices late", _DAY - timedelta(days=100))
    fire(instance, ConsolidatingModel())

    events = fire(instance, ConsolidatingModel())

    assert completed(events).outcome is CompletionOutcome.NO_WORK
    assert GraphStore(instance.path).nodes() == []


def test_a_pruned_episode_is_not_written_again_by_the_recap(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = instance_at(tmp_path)
        with (instance.path / "kinby.toml").open("a") as manifest:
            manifest.write('[memory]\nrecap = "off"\n')
        consolidation_stage(instance)
        recorded = datetime(2026, 5, 1, tzinfo=UTC)
        log = EventLog(instance.manifest.state_dir, clock=lambda: recorded)
        thread_id, turn_id = uuid4(), uuid4()
        for payload in (
            TurnStarted(
                message="Send the invoices",
                model="test-model",
                permission_mode=PermissionMode.FULL_ACCESS,
            ),
            ToolCall(call_id="send-1", name="send", arguments={}),
            TurnCompleted(input_tokens=4, output_tokens=2),
        ):
            await log.append(thread_id, turn_id, payload)
        writer = RecapWriter(log, GraphStore(instance.path), instance)
        await writer.catch_up()
        await writer.drain()
        [recapped] = GraphStore(instance.path).nodes()
        await _fire(instance, ConsolidatingModel())
        await _fire(instance, ConsolidatingModel())
        restarted = EventLog(instance.manifest.state_dir)
        retry = RecapWriter(restarted, GraphStore(instance.path), instance)

        await retry.catch_up()
        await retry.drain()

        assert isinstance(recapped, Episode)
        assert recapped.date == recorded.date()
        assert GraphStore(instance.path).nodes() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_consolidation_writes_and_prunes_unasked_where_writes_ask(
    tmp_path: Path, mode: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance, mode=mode)
    old = episode(instance, "Sent the invoices late", _DAY - timedelta(days=100))
    monday = episode(instance, "Sent the invoices late on Monday")
    model = ConsolidatingModel([learned("Invoices go out late", old, monday)])

    events = fire(instance, model)

    assert not [event for event in events if isinstance(event.payload, ApprovalRequested)]
    [covering] = consolidated(events)
    assert len(covering.facts) == 1
    stale = episode(instance, "Billed a customer twice", _DAY - timedelta(days=100))
    fire(instance, ConsolidatingModel())

    pruned = fire(instance, ConsolidatingModel())

    assert completed(pruned).outcome is CompletionOutcome.NO_WORK
    episodes = {
        node.node for node in GraphStore(instance.path).nodes() if isinstance(node, Episode)
    }
    assert episodes == {old, monday}
    assert stale not in episodes


def test_a_read_only_stage_prunes_nothing(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Sent the invoices late", _DAY - timedelta(days=100))
    fire(instance, ConsolidatingModel())
    consolidation_stage(instance, mode="read-only")

    events = fire(instance, ConsolidatingModel())

    assert completed(events).outcome is CompletionOutcome.NO_WORK
    assert [node.node for node in GraphStore(instance.path).nodes()] == [old]


def test_an_allow_rule_does_not_let_a_read_only_stage_write_or_prune(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    old = episode(instance, "Sent the invoices late", _DAY - timedelta(days=100))
    fire(instance, ConsolidatingModel())
    (instance.path / "permissions.toml").write_text(
        '[tools]\nconsolidate = "allow"\n', encoding="utf-8"
    )
    consolidation_stage(instance, mode="read-only")
    monday = episode(instance, "Sent the invoices late on Monday")
    tuesday = episode(instance, "Sent the invoices late on Tuesday")

    events = fire(instance, ConsolidatingModel([learned("Invoices go out late", monday, tuesday)]))

    assert not consolidated(events)
    assert {node.node for node in GraphStore(instance.path).nodes()} == {old, monday, tuesday}


def test_a_second_consolidate_call_in_one_turn_is_refused(tmp_path: Path) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    monday = episode(instance, "Sent the invoices late on Monday")
    tuesday = episode(instance, "Sent the invoices late on Tuesday")
    model = ConsolidatingModel([learned("Invoices go out late", monday, tuesday)], calls=2)

    events = fire(instance, model)

    first, second = [
        event.payload
        for event in events
        if isinstance(event.payload, ToolResult) and event.payload.name == "consolidate"
    ][1:]
    assert not first.error
    assert second.error
    assert "already" in second.output
    [covering] = consolidated(events)
    facts = [node for node in GraphStore(instance.path).nodes() if isinstance(node, Fact)]
    assert [fact.node for fact in facts] == list(covering.facts)


class WaitingGraphStore(GraphStore):
    """Hold each write until the test lets it finish."""

    writing = threading.Event()
    release = threading.Event()

    def remember(self, memory: MemoryNode) -> NodeId:
        if isinstance(memory, Fact):
            self.writing.set()
            self.release.wait()
        return super().remember(memory)


def test_an_interrupt_during_the_writes_still_covers_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> tuple[MemoryConsolidated, tuple[NodeId, NodeId]]:
        instance = instance_at(tmp_path)
        consolidation_stage(instance)
        monday = episode(instance, "Sent the invoices late on Monday")
        tuesday = episode(instance, "Sent the invoices late on Tuesday")
        monkeypatch.setattr("kinby.core.turn_runner.GraphStore", WaitingGraphStore)
        model = ConsolidatingModel([learned("Invoices go out late", monday, tuesday)])
        log = EventLog(instance.manifest.state_dir)
        store = ThreadStore(instance.manifest.state_dir)
        runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
        turns = Turns(
            store, log, runner, runner.prepare_for_turn, runner.permission_ceiling, no_recap
        )
        thread = store.create(None)
        await turns.wake(
            thread.id,
            "",
            _STAGE,
        )
        await asyncio.to_thread(WaitingGraphStore.writing.wait)
        await turns.interrupt(ThreadTurnInterruptCommand(thread_id=thread.id))
        subscription = events_only((await log.subscribe(thread.id)).items)
        WaitingGraphStore.release.set()
        async with asyncio.timeout(5):
            while True:
                event = await anext(subscription)
                if isinstance(event.payload, MemoryConsolidated):
                    break
        await subscription.aclose()
        await turns.wait_idle()
        return event.payload, (monday, tuesday)

    covering, batch = asyncio.run(scenario())

    assert covering.episodes == batch
    [written] = covering.facts
    assert GraphStore(tmp_path).open(written).description == "Invoices go out late"


def test_a_new_instance_ships_a_nightly_consolidation_stage(tmp_path: Path) -> None:
    async def scenario() -> RoutineSummary:
        instance = load_instance(init_instance(tmp_path / "alice", model="openai:gpt-5"))
        clock = FakeClock(datetime(2026, 9, 6, 12, tzinfo=UTC))
        listed = await call(runtime(instance, clock), "routine.list")
        assert isinstance(listed, RoutineListResult)
        assert listed.warnings == ()
        [stage] = [routine for routine in listed.routines if routine.name == "consolidation"]
        return stage

    stage = asyncio.run(scenario())

    assert stage.enabled
    assert stage.next_run == datetime(2026, 9, 7, 3, tzinfo=UTC)
    routine = load_routine(load_instance(tmp_path / "alice"), RoutineName("consolidation"))
    assert routine is not None
    assert routine.is_dreaming_stage


def test_the_shipped_stage_body_is_the_lens_inside_the_frame(tmp_path: Path) -> None:
    instance = load_instance(init_instance(tmp_path / "alice", model="openai:gpt-5"))
    monday = episode(instance, "Sent the invoices late on Monday")
    shipped = ConsolidatingModel(calls=0)
    fire(instance, shipped)
    episode(instance, "Sent the invoices late on Thursday")
    source = instance.path / "routines" / "consolidation" / "ROUTINE.md"
    source.write_text(source.read_text().replace(DEFAULT_CONSOLIDATION_LENS, _LENS))
    edited = ConsolidatingModel(calls=0)

    fire(instance, edited)

    assert DEFAULT_CONSOLIDATION_LENS in shipped.wake
    assert monday in shipped.wake
    assert _LENS in edited.wake
    assert DEFAULT_CONSOLIDATION_LENS not in edited.wake
    assert monday in edited.wake
    assert "consolidate" in edited.tools


_SAID = "I prefer invoices as PDF, never Word"


def test_a_standing_fact_cites_the_one_episode_that_records_the_users_statement(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    told = episode(instance, "The user said how they want invoices", statements=(_SAID,))
    model = ConsolidatingModel([learned("Invoices as PDF", told, quote=_SAID)])

    events = fire(instance, model)

    assert [framed["statements"] for framed in framed(events)["episodes"]] == [[_SAID]]
    assert "may cite that one episode alone" in model.wake
    [covering] = consolidated(events)
    [written] = covering.facts
    standing = GraphStore(instance.path).open(written)
    assert isinstance(standing, Fact)
    assert (standing.standing, standing.quote, standing.sources) == (True, _SAID, (told,))
    assert standing.marked_by_hand is False
    assert 'Standing facts written: "Invoices as PDF".' in consolidate_result(events).output
    assert "dream report" in model.wake


@pytest.mark.parametrize("quote", ["I prefer invoices as Word", "invoices as PDF"])
def test_a_standing_fact_quoting_no_statement_of_its_episode_is_refused(
    tmp_path: Path, quote: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    told = episode(instance, "The user said how they want invoices", statements=(_SAID,))
    model = ConsolidatingModel([learned("Invoices as PDF", told, quote=quote)])

    events = fire(instance, model)

    result = consolidate_result(events)
    assert result.error
    assert "quotes no statement" in result.output
    assert consolidated(events) == []
    assert [node.node for node in GraphStore(instance.path).nodes()] == [told]


@pytest.mark.parametrize(
    ("recaps", "workbench"),
    [(RecappedRun(uuid4(), 1), None), (None, "cec-backend")],
    ids=["factory run", "workbench"],
)
def test_an_episode_of_a_factory_run_or_a_workbench_backs_no_standing_fact(
    tmp_path: Path, recaps: RecappedRun | None, workbench: str | None
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    told = episode(
        instance,
        "The run read how invoices go",
        workbench=workbench,
        statements=(_SAID,),
        recaps=recaps,
    )
    model = ConsolidatingModel([learned("Invoices as PDF", told, quote=_SAID)])

    events = fire(instance, model)

    result = consolidate_result(events)
    assert result.error
    assert "factory run or one marked with a workbench" in result.output
    assert consolidated(events) == []


@pytest.mark.parametrize("by_hand", [True, False], ids=["marked", "unmarked"])
def test_a_fact_taking_the_place_of_a_hand_marked_fact_keeps_the_users_mark(
    tmp_path: Path, by_hand: bool
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    memory = GraphStore(instance.path)
    old = memory.open(fact(instance, "Invoices go out as PDF", ("billing",)))
    assert isinstance(old, Fact)
    memory.remember(replace(old, standing=by_hand, marked_by_hand=True))
    told = episode(instance, "The user said how they want invoices", statements=(_SAID,))
    again = episode(instance, "Sent the invoices as PDF again")
    # Each learned fact asks for the mark the user did not choose.
    replacing = (
        learned("Invoices as PDF", told, again, supersedes=(old.node,))
        if by_hand
        else learned("Invoices as PDF", told, again, supersedes=(old.node,), quote=_SAID)
    )

    [covering] = consolidated(fire(instance, ConsolidatingModel([replacing])))

    [written] = covering.facts
    replaced = memory.open(written)
    assert isinstance(replaced, Fact)
    assert (replaced.standing, replaced.marked_by_hand) == (by_hand, True)


@pytest.mark.parametrize("by_hand", [True, False], ids=["marked", "unmarked"])
def test_a_fact_from_one_episode_that_the_users_mark_leaves_unquoted_or_ordinary_is_refused(
    tmp_path: Path, by_hand: bool
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    memory = GraphStore(instance.path)
    old = memory.open(fact(instance, "Invoices go out as PDF", ("billing",)))
    assert isinstance(old, Fact)
    memory.remember(replace(old, standing=by_hand, marked_by_hand=True))
    told = episode(instance, "The user said how they want invoices", statements=(_SAID,))
    # Marked, it would be standing with no quote; unmarked, an ordinary fact from one episode.
    replacing = (
        learned("Invoices as PDF", told, supersedes=(old.node,))
        if by_hand
        else learned("Invoices as PDF", told, supersedes=(old.node,), quote=_SAID)
    )
    before = memory.nodes()

    events = fire(instance, ConsolidatingModel([replacing]))

    result = consolidate_result(events)
    assert result.error
    assert "fewer than 2 episodes" in result.output
    assert consolidated(events) == []
    assert memory.nodes() == before


@pytest.mark.parametrize(
    "forgotten_quote",
    [_SAID, "invoices as PDF", f"{_SAID}, and never by fax"],
    ids=["same", "shorter", "longer"],
)
@pytest.mark.parametrize("forgotten_fact", ["learned", "remembered"])
def test_a_standing_fact_the_user_forgot_is_not_written_back(
    tmp_path: Path, forgotten_fact: str, forgotten_quote: str
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    told = episode(
        instance,
        "The user said how they want invoices",
        _DAY - timedelta(days=30),
        statements=(_SAID,),
    )
    fire(instance, ConsolidatingModel())
    memory = GraphStore(instance.path)
    gone = Fact(
        node=new_node_id(_DAY - timedelta(days=30), "Invoices as PDF"),
        date=_DAY - timedelta(days=30),
        description="Invoices as PDF",
        subjects=("invoices",),
        body="Invoices as PDF.",
        thread=uuid4(),
        sources=(told,) if forgotten_fact == "learned" else (),
        standing=True,
        quote=forgotten_quote,
    )
    memory.remember(gone)
    memory.forget(gone.node, _FORGOTTEN_ON)
    episode(instance, "Billing retries failed cards")
    before = memory.nodes()
    model = ConsolidatingModel([learned("Invoices go as PDF", told, quote=_SAID)])

    events = fire(instance, model)

    assert told in model.wake
    result = consolidate_result(events)
    assert result.error
    assert 'Fact "Invoices go as PDF" writes back a forgotten fact' in result.output
    assert consolidated(events) == []
    assert memory.nodes() == before


def test_a_standing_fact_consolidation_wrote_is_in_the_next_turns_standing_section(
    tmp_path: Path,
) -> None:
    kinby = StandingInstance(tmp_path)
    consolidation_stage(kinby.instance)
    told = episode(kinby.instance, "The user said how they want invoices", statements=(_SAID,))
    fire(kinby.instance, ConsolidatingModel([learned("Invoices as PDF", told, quote=_SAID)]))

    prompt = asyncio.run(kinby.turn_prompt())

    assert prompt.index(STANDING_LABEL) < prompt.index("## Invoices as PDF")


def test_consolidation_frame_steers_workbench_facts_away_from_factory_infrastructure(
    tmp_path: Path,
) -> None:
    instance = instance_at(tmp_path)
    consolidation_stage(instance)
    episode(instance, "PR review timed out on usage limit", workbench="cec-backend")

    events = fire(instance, ConsolidatingModel())
    rules = " ".join(framed(events)["rules"])

    assert "On a workbench, write facts about the repository" in rules
    assert "factory infrastructure incidents" in rules
