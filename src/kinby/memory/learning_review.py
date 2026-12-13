"""The learning review, the dreaming stage that judges whether the instance learned from its
memory (ADR 0101)."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import TypeAdapter

from kinby.contracts import (
    Event,
    EventType,
    FactoryRunOrigin,
    MemoryRecalled,
    NodeId,
    Origin,
    RoutineOrigin,
    RunStop,
    RunStopped,
    StepAttempt,
    StepEnding,
    StepId,
    ToolResult,
    TurnRated,
    TurnStarted,
    TurnVerdict,
)
from kinby.memory.facade import Episode, Fact, RecappedRun, RecappedTurn
from kinby.plugins.tools import Tool, tool

if TYPE_CHECKING:
    from kinby.core.events import EventLog
    from kinby.memory.graph import GraphStore

_WEEK = timedelta(days=7)
#: The events the review folds.
_REVIEWED_EVENTS = frozenset(
    {
        EventType.TURN_STARTED,
        EventType.TOOL_RESULT,
        EventType.TURN_RATED,
        EventType.MEMORY_RECALLED,
        EventType.RUN_STOPPED,
    }
)
#: How much of a failed tool's output the frame keeps, from the end, where it says why it failed.
_OUTPUT_TAIL = 2_000
#: How much of an attempt's summary the frame keeps, from the end.
_SUMMARY_TAIL = 1_000
#: How much of an episode's body the frame keeps.
_EPISODE_BODY_LIMIT = 4_000
#: The most bad turns and most bad runs one learning review frames, newest first.
WORK_LIMIT = 40
#: The most matching facts one bad turn or run cites, by subject overlap then newest.
MATCH_LIMIT = 10
#: The most recalled facts one bad turn or run cites, matching ones first then in recall order.
RECALLED_LIMIT = 20
#: The most unique facts whose bodies appear once in the frame, most referenced then newest.
FACT_LIMIT = 60

_RULES = (
    "Each turn and factory run below went badly this week: a tool failed, a step ran again "
    "after a retry or a send-back, or the user rated a turn bad.",
    "Each turn and run names its matching_facts and recalled_facts by node id; their bodies "
    "appear once in facts below.",
    "A repeated mistake: the turn or run went wrong in a way a matching fact already "
    "described, and it did not recall that fact.",
    "An ignored lesson: the turn or run recalled a fact and then did what the fact warned against.",
    "Name only these two verdicts, and only where the facts support them. A bad week may "
    "hold neither.",
)
_CONTRACT = (
    "Write nothing and propose nothing. Your final message is the dream report: each "
    "repeated mistake and ignored lesson, citing the turn by its thread and turn ids or the "
    "run by its run id and its workbench, and the fact by its node id."
)


@dataclass(frozen=True)
class _FailedTool:
    tool: str
    output: str


@dataclass
class _TurnLog:
    """What the event log holds of one turn."""

    thread: UUID
    turn: UUID
    at: datetime
    message: str
    origin: Origin
    failed_tools: list[_FailedTool] = field(default_factory=list)
    #: The current rating: a later one replaces an earlier one.
    rating: TurnRated | None = None
    recalled: list[NodeId] = field(default_factory=list)

    @property
    def bad_rating(self) -> TurnRated | None:
        bad = self.rating is not None and self.rating.verdict is TurnVerdict.BAD
        return self.rating if bad else None

    @property
    def went_badly(self) -> bool:
        return bool(self.failed_tools) or self.bad_rating is not None


@dataclass
class _RunLog:
    """What the event log holds of one factory run: its agent steps' turns, its stops, and the
    recalls its steps made outside a turn here."""

    turns: list[_TurnLog] = field(default_factory=list)
    stops: list[RunStop] = field(default_factory=list)
    recalled: list[NodeId] = field(default_factory=list)

    @property
    def attempts(self) -> list[StepAttempt]:
        return [attempt for stop in self.stops for attempt in stop.attempts]

    @property
    def workbench(self) -> str | None:
        """The workbench of the line the run belongs to. None for a run made before lines."""
        return next((stop.workbench for stop in self.stops if stop.workbench is not None), None)

    @property
    def started(self) -> datetime:
        return min(
            [turn.at for turn in self.turns] + [attempt.started_at for attempt in self.attempts]
        )

    @property
    def went_badly(self) -> bool:
        # A step's second attempt follows a retry or a send-back.
        ran_again = any(attempt.attempt > 1 for attempt in self.attempts)
        return ran_again or any(turn.went_badly for turn in self.turns)


@dataclass(frozen=True)
class _FramedAttempt:
    step: StepId
    attempt: int
    ending: StepEnding | None
    outcome: str | None
    summary: str


@dataclass(frozen=True)
class _FramedEpisode:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    body: str


@dataclass(frozen=True)
class _FramedFact:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    body: str
    workbench: str | None = None


@dataclass(frozen=True)
class _BadTurn:
    thread: UUID
    turn: UUID
    at: datetime
    message: str
    failed_tools: tuple[_FailedTool, ...]
    rating: TurnRated | None
    episodes: tuple[_FramedEpisode, ...]
    matching_facts: tuple[NodeId, ...]
    recalled_facts: tuple[NodeId, ...]


@dataclass(frozen=True)
class _BadRun:
    run: UUID
    workbench: str | None
    attempts: tuple[_FramedAttempt, ...]
    failed_tools: tuple[_FailedTool, ...]
    bad_ratings: tuple[TurnRated, ...]
    episodes: tuple[_FramedEpisode, ...]
    matching_facts: tuple[NodeId, ...]
    recalled_facts: tuple[NodeId, ...]


@dataclass(frozen=True)
class _ReviewFrame:
    rules: tuple[str, ...]
    contract: str
    turns: tuple[_BadTurn, ...]
    runs: tuple[_BadRun, ...]
    facts: tuple[_FramedFact, ...]


_FRAME = TypeAdapter(_ReviewFrame)


def _frame_attempt(attempt: StepAttempt) -> _FramedAttempt:
    return _FramedAttempt(
        step=attempt.step,
        attempt=attempt.attempt,
        ending=attempt.ending,
        outcome=attempt.outcome,
        summary=attempt.summary[-_SUMMARY_TAIL:],
    )


def _frame_episode(episode: Episode) -> _FramedEpisode:
    return _FramedEpisode(
        node=episode.node,
        date=episode.date,
        description=episode.description,
        subjects=episode.subjects,
        body=episode.body[:_EPISODE_BODY_LIMIT],
    )


def _frame_fact(fact: Fact) -> _FramedFact:
    return _FramedFact(
        node=fact.node,
        date=fact.date,
        description=fact.description,
        subjects=fact.subjects,
        body=fact.body,
        workbench=fact.workbench,
    )


def _keep_facts[T: (_BadTurn, _BadRun)](
    items: tuple[T, ...], kept: frozenset[NodeId]
) -> tuple[T, ...]:
    return tuple(
        replace(
            item,
            matching_facts=tuple(node for node in item.matching_facts if node in kept),
            recalled_facts=tuple(node for node in item.recalled_facts if node in kept),
        )
        for item in items
    )


def learning_review_step(graph: GraphStore, log: EventLog, *, today: Callable[[], date]) -> Tool:
    """The stage's code step: frame the week before *today*'s turns and factory runs that went
    badly, or report no work."""

    @tool(write=False)
    def learning_review() -> str | None:
        """Frame the week's turns and factory runs that went badly, each with the facts a memory
        search matches for it and the facts it recalled."""
        until = today()
        since = until - _WEEK
        with log.reader() as reader:
            # A turn of the week stores its events from its start on, so the read starts there.
            week_on = reader.events_of(_REVIEWED_EVENTS, since=datetime.combine(since, time(), UTC))
            turns, runs = _read(week_on, since=since, until=until)
        bad_turns = sorted(
            (turn for turn in turns if turn.went_badly),
            key=lambda turn: turn.at,
            reverse=True,
        )[:WORK_LIMIT]
        bad_runs = sorted(
            ((run_id, run) for run_id, run in runs.items() if run.went_badly),
            key=lambda item: item[1].started,
            reverse=True,
        )[:WORK_LIMIT]
        if not bad_turns and not bad_runs:
            return None
        nodes = graph.nodes()
        facts = {node.node: node for node in nodes if isinstance(node, Fact)}
        episodes = [node for node in nodes if isinstance(node, Episode)]

        def matching(
            recaps: Sequence[Episode], started: datetime, workbench: str | None = None
        ) -> tuple[NodeId, ...]:
            # A fact holds only the day it was learned, so one from the work's own day may have
            # come after it, and is left out.
            subjects = dict.fromkeys(subject for recap in recaps for subject in recap.subjects)
            subject_keys = {subject.casefold() for subject in subjects}
            hits: Counter[NodeId] = Counter()
            for subject in subjects:
                for hit in graph.recall(subject, workbench=workbench):
                    found = facts.get(hit.node)
                    if found is not None and found.date < started.date():
                        hits[hit.node] += 1
            ranked = sorted(
                hits,
                key=lambda node: (
                    len(subject_keys & {s.casefold() for s in facts[node].subjects}),
                    hits[node],
                    facts[node].date,
                    node,
                ),
                reverse=True,
            )
            return tuple(ranked[:MATCH_LIMIT])

        def recalled(
            recalled_nodes: Iterable[NodeId], *, matching_facts: Sequence[NodeId]
        ) -> tuple[NodeId, ...]:
            live = [node for node in dict.fromkeys(recalled_nodes) if node in facts]
            matched = frozenset(matching_facts)
            prioritized = [node for node in live if node in matched]
            others = [node for node in live if node not in matched]
            return tuple((prioritized + others)[:RECALLED_LIMIT])

        def frame_turn(turn: _TurnLog) -> _BadTurn:
            recaps = tuple(
                episode
                for episode in episodes
                if episode.recaps == RecappedTurn(turn.thread, turn.turn)
            )
            matched = matching(recaps, turn.at)
            return _BadTurn(
                thread=turn.thread,
                turn=turn.turn,
                at=turn.at,
                message=turn.message,
                failed_tools=tuple(turn.failed_tools),
                rating=turn.bad_rating,
                episodes=tuple(_frame_episode(episode) for episode in recaps),
                matching_facts=matched,
                recalled_facts=recalled(turn.recalled, matching_facts=matched),
            )

        def frame_run(run_id: UUID, run: _RunLog) -> _BadRun:
            recaps = tuple(
                episode
                for episode in episodes
                if isinstance(episode.recaps, RecappedRun) and episode.recaps.run == run_id
            )
            matched = matching(recaps, run.started, run.workbench)
            return _BadRun(
                run=run_id,
                workbench=run.workbench,
                attempts=tuple(_frame_attempt(attempt) for attempt in run.attempts),
                failed_tools=tuple(failed for turn in run.turns for failed in turn.failed_tools),
                bad_ratings=tuple(
                    rating for turn in run.turns if (rating := turn.bad_rating) is not None
                ),
                episodes=tuple(_frame_episode(episode) for episode in recaps),
                matching_facts=matched,
                recalled_facts=recalled(
                    [*(node for turn in run.turns for node in turn.recalled), *run.recalled],
                    matching_facts=matched,
                ),
            )

        framed_turns = tuple(frame_turn(turn) for turn in bad_turns)
        framed_runs = tuple(frame_run(run_id, run) for run_id, run in bad_runs)
        references: Counter[NodeId] = Counter()
        for item in (*framed_turns, *framed_runs):
            for node in {*item.matching_facts, *item.recalled_facts}:
                references[node] += 1
        kept_ids = sorted(
            references,
            key=lambda node: (references[node], facts[node].date, node),
            reverse=True,
        )[:FACT_LIMIT]
        kept = frozenset(kept_ids)
        framed_turns = _keep_facts(framed_turns, kept)
        framed_runs = _keep_facts(framed_runs, kept)

        frame = _ReviewFrame(
            rules=_RULES,
            contract=_CONTRACT,
            turns=framed_turns,
            runs=framed_runs,
            facts=tuple(_frame_fact(facts[node]) for node in kept_ids),
        )
        return _FRAME.dump_json(frame, indent=2).decode()

    return learning_review


def _read(
    events: Iterable[Event], *, since: date, until: date
) -> tuple[list[_TurnLog], dict[UUID, _RunLog]]:
    """The work turns that started from *since* until before *until*, and the factory runs with
    a turn, a stop or a recall in that time. A dreaming stage's turns are not work."""
    turns: dict[tuple[UUID, UUID], _TurnLog] = {}
    runs: defaultdict[UUID, _RunLog] = defaultdict(_RunLog)
    for event in events:
        turn = turns.get((event.thread_id, event.turn_id))
        in_week = since <= event.timestamp.date() < until
        match event.payload:
            case TurnStarted(message=message, origin=origin) if in_week:
                turns[event.thread_id, event.turn_id] = _TurnLog(
                    event.thread_id, event.turn_id, event.timestamp, message, origin
                )
            case ToolResult(error=True, name=name, output=output) if turn is not None:
                turn.failed_tools.append(_FailedTool(name, output[-_OUTPUT_TAIL:]))
            case TurnRated() as rating if turn is not None:
                turn.rating = rating
            case MemoryRecalled(nodes=nodes) if turn is not None:
                turn.recalled.extend(nodes)
            case MemoryRecalled(nodes=nodes, step=step) if step is not None and in_week:
                # A step's recall outside a turn here, on its run's thread.
                runs[event.thread_id].recalled.extend(nodes)
            case RunStopped(stop=stop) if in_week:
                runs[event.thread_id].stops.append(stop)
    work: list[_TurnLog] = []
    for turn in turns.values():
        match turn.origin:
            case FactoryRunOrigin(run_id=run_id):
                runs[run_id].turns.append(turn)
            case RoutineOrigin(dreaming_stage=True):
                pass
            case _:
                work.append(turn)
    return work, dict(runs)
