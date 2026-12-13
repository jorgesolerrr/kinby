"""Consolidation, the dreaming stage that turns uncovered episodes into cited facts (ADR 0099)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import TypeAdapter
from pydantic.dataclasses import dataclass

from kinby.contracts import EventType, MemoryConsolidated, NodeId, ToolResult
from kinby.memory.facade import Episode, Fact, RecappedRun, new_node_id
from kinby.memory.quote import quoted
from kinby.plugins.tools import Tool, tool

if TYPE_CHECKING:
    from kinby.core.events import EventLog
    from kinby.memory.graph import ForgottenFact, GraphStore

#: The most episodes one consolidation reviews, so a first run on a large graph fits its budget.
BATCH_LIMIT = 20
#: The most facts a frame shows, those on the most batch subjects first, then the newest.
FACT_LIMIT = 25
#: The most earlier episodes a frame shows, ranked as its facts are.
EARLIER_LIMIT = 20
#: How old a covered episode no live fact cites gets before it is pruned (ADR 0074).
PRUNE_AGE = timedelta(days=90)
#: The fewest episodes a fact cites, since one episode repeats nothing.
MIN_SOURCES = 2

_RULES = (
    "Write a fact for a lesson or detail several episodes repeat, and an area fact for an area "
    "of the work they share: where it lives, what was decided about it, and why. A fact cites "
    "at least two episodes, so one episode alone makes no fact, except a standing fact.",
    "A standing fact is something the user stated about themselves or about how they want work "
    "done, which applies whatever the task. Write one from an episode's statements: its quote is "
    "one of them, copied exactly, and it may cite that one episode alone. An episode of a "
    "factory run or one marked with a workbench backs no standing fact.",
    "Every fact cites as sources the episodes it was learned from: episodes of this batch, "
    "earlier episodes, or the sources of a fact shown here.",
    "Earlier episodes were reviewed on another night and taught no fact alone. Cite one with "
    "an episode of this batch that repeats its lesson or shares its area.",
    "An area is a subject, and the latest fact about a subject wins. To update an area fact, "
    "write a new fact on its subject that cites its sources and the new episodes and supersedes "
    "it.",
    "Facts shown here that overlap, telling the same lesson or area twice, become one fact that "
    "cites their sources and supersedes every one of them.",
    "Keep a fact short and scannable, to be followed: where an area lives, what is decided now, "
    "and the gotchas to avoid. Leave out the run-by-run history; the episodes keep it.",
    "Each subject holds the episodes, facts and forgotten facts of one workbench, or of none. "
    "Earlier episodes show their description and subjects only.",
    "On a workbench, write facts about the repository: its code, conventions, tests, and review "
    "lessons. Leave out factory infrastructure incidents (usage limits, transient timeouts, "
    "prepare or publish failures, step ordering); those belong to hub operations, not a "
    "workbench's memory.",
    "Write nothing the episodes do not support. A batch that teaches nothing needs no fact.",
    "The user forgot the forgotten facts: do not write them back. A fact citing a forgotten "
    "fact's sources or quoting its quote is refused unless it also cites an episode recorded "
    "after the forget.",
)
_CONTRACT = (
    "Call consolidate once with every fact. The call covers every episode of this batch, "
    "including those that produced no fact. A refused call writes nothing and covers nothing. "
    "A fact citing the sources of a fact shown here, or superseding one, that changed since this "
    "frame is skipped, and the episodes it cites stay uncovered. Your final message is the dream "
    "report: each fact written, with its sources, and the standing facts among them."
)


@dataclass(frozen=True)
class LearnedFact:
    """One fact consolidation learned, citing the episodes it came from."""

    description: str
    subjects: tuple[str, ...]
    body: str
    sources: tuple[NodeId, ...]
    #: The facts shown in the frame this one replaces.
    supersedes: tuple[NodeId, ...] = ()
    #: One statement a source episode records, which makes the fact standing.
    quote: str | None = None


@dataclass(frozen=True)
class _FramedEpisode:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    body: str
    statements: tuple[str, ...] = ()


@dataclass(frozen=True)
class _FramedEarlierEpisode:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]


@dataclass(frozen=True)
class _FramedFact:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    body: str
    sources: tuple[NodeId, ...]


@dataclass(frozen=True)
class _FramedForgottenFact:
    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    sources: tuple[NodeId, ...]
    forgotten_on: date | None


@dataclass(frozen=True)
class _Subject:
    subject: str
    workbench: str | None
    episodes: tuple[NodeId, ...]
    earlier: tuple[NodeId, ...]
    facts: tuple[NodeId, ...]
    forgotten: tuple[NodeId, ...]


@dataclass(frozen=True)
class _ConsolidationFrame:
    """What the code step hands the model, and the record the consolidate tool checks against."""

    rules: tuple[str, ...]
    contract: str
    subjects: tuple[_Subject, ...]
    episodes: tuple[_FramedEpisode, ...]
    earlier: tuple[_FramedEarlierEpisode, ...]
    facts: tuple[_FramedFact, ...]
    forgotten: tuple[_FramedForgottenFact, ...]

    @property
    def batch(self) -> tuple[NodeId, ...]:
        return tuple(episode.node for episode in self.episodes)

    @property
    def citable(self) -> frozenset[NodeId]:
        return (
            frozenset(self.batch)
            | {episode.node for episode in self.earlier}
            | {source for fact in (*self.facts, *self.forgotten) for source in fact.sources}
        )


@dataclass(frozen=True)
class _Consolidated:
    """What a consolidate call wrote and covered, and the changed facts it skipped for."""

    facts: tuple[NodeId, ...]
    episodes: tuple[NodeId, ...]
    changed: tuple[NodeId, ...]
    #: The descriptions of the standing facts written.
    standing: tuple[str, ...]


_FRAME = TypeAdapter(_ConsolidationFrame)
#: Writes a consolidate call started, held until they finish, since the loop holds tasks weakly.
_finishing: set[asyncio.Task[_Consolidated]] = set()


class ConsolidationRefused(ValueError):
    """A consolidate call the batch does not support. Nothing was written."""


def consolidation_step(
    graph: GraphStore, log: EventLog, *, today: Callable[[], date], prune: bool
) -> Tool:
    """The stage's code step: prune, then frame the oldest uncovered episodes or report no work.

    It prunes only when *prune*, which the gate grants when the stage's writes need no approval.
    """

    @tool(write=False)
    def consolidate() -> str | None:
        """Prune old episodes, then frame the oldest uncovered ones with what is on their
        subjects: earlier episodes no fact cites, facts, and forgotten facts."""
        with log.reader() as reader:
            covered = {
                node
                for event in reader.events_of({EventType.MEMORY_CONSOLIDATED})
                if isinstance(event.payload, MemoryConsolidated)
                for node in event.payload.episodes
            }
        cutoff = today() - PRUNE_AGE
        if prune:
            _prune(graph, covered, cutoff)
        nodes = graph.nodes()
        episodes = [node for node in nodes if isinstance(node, Episode)]
        facts = [node for node in nodes if isinstance(node, Fact)]
        batch = sorted(
            (episode for episode in episodes if episode.node not in covered),
            key=lambda episode: (episode.date, episode.node),
        )[:BATCH_LIMIT]
        if not batch:
            return None
        cited = {source for fact in facts for source in fact.sources}
        earlier = [
            episode
            for episode in episodes
            if episode.node in covered and episode.node not in cited and episode.date >= cutoff
        ]
        frame = _frame(batch, earlier, facts, graph.forgotten_facts())
        return _FRAME.dump_json(frame, indent=2).decode()

    return consolidate


def consolidate_tool(
    graph: GraphStore,
    log: EventLog,
    thread_id: UUID,
    turn_id: UUID,
    *,
    today: Callable[[], date],
) -> Tool:
    """The model's one write on a consolidation turn, checked against the turn's frame."""

    async def write_and_cover(
        frame: _ConsolidationFrame, facts: tuple[LearnedFact, ...]
    ) -> _Consolidated:
        consolidated = await asyncio.to_thread(_write, graph, frame, facts, thread_id, today())
        # The log, not the turn's emit, which refuses events once the turn is interrupted.
        await log.append(
            thread_id,
            turn_id,
            MemoryConsolidated(episodes=consolidated.episodes, facts=consolidated.facts),
        )
        return consolidated

    @tool(write=True)
    async def consolidate(facts: tuple[LearnedFact, ...]) -> str:
        """Write this consolidation's facts and cover every episode of its batch.

        Each fact cites as sources at least two episodes it was learned from: episodes of the
        batch, earlier episodes the frame shows, or the sources of a fact it shows. A standing
        fact quotes one statement of a source episode, and may cite that episode alone. A fact
        citing a forgotten fact's sources or quoting its quote is refused unless it also cites an
        episode recorded after the forget. A fact supersedes the facts the frame shows that it
        replaces, which then leave recall. Call with no facts when the batch teaches nothing. A
        refused call writes nothing and covers nothing. A fact citing the sources of a shown fact,
        or superseding one, that changed since the frame is skipped, and the episodes it cites
        stay uncovered.
        """
        frame = await asyncio.to_thread(_turn_frame, log, thread_id, turn_id)
        writing = asyncio.create_task(write_and_cover(frame, facts))
        _finishing.add(writing)
        writing.add_done_callback(_finishing.discard)
        # An interrupt cancels this call but not the writes, so no fact lands without coverage.
        consolidated = await asyncio.shield(writing)
        report = (
            f"Wrote {len(consolidated.facts)} facts "
            f"and covered {len(consolidated.episodes)} episodes."
        )
        if consolidated.standing:
            standing = ", ".join(f'"{description}"' for description in consolidated.standing)
            report += f" Standing facts written: {standing}."
        if consolidated.changed:
            changed = ", ".join(f'"{node}"' for node in consolidated.changed)
            report += (
                f" Skipped the facts citing the sources of {changed} or superseding them, which "
                "changed since the frame. Their episodes stay uncovered for the next consolidation."
            )
        return report

    return replace(consolidate, consolidation=True)


def _prune(graph: GraphStore, covered: set[NodeId], cutoff: date) -> None:
    """Delete each episode from before *cutoff* that is covered and cited by no live fact."""
    nodes = graph.nodes()
    cited = {source for node in nodes if isinstance(node, Fact) for source in node.sources}
    for node in nodes:
        if (
            isinstance(node, Episode)
            and node.date < cutoff
            and node.node in covered
            and node.node not in cited
        ):
            graph.prune(node.node)


def _frame(
    batch: list[Episode],
    earlier: list[Episode],
    facts: list[Fact],
    forgotten: list[ForgottenFact],
) -> _ConsolidationFrame:
    """Frame *batch* with the *earlier* episodes, facts and forgotten facts on its subjects.

    A subject matches only within one workbench, unmarked with unmarked, so no repository's
    work frames another's or the user's own.
    """
    subjects: dict[_Key, str] = {}
    for episode in batch:
        for subject in episode.subjects:
            subjects.setdefault((episode.workbench, subject.casefold()), subject)
    framed_earlier = _ranked(subjects, earlier)[:EARLIER_LIMIT]
    framed_facts = _ranked(subjects, facts)[:FACT_LIMIT]
    framed_forgotten = [gone for gone in forgotten if _shared(subjects, gone.fact)]
    return _ConsolidationFrame(
        rules=_RULES,
        contract=_CONTRACT,
        subjects=tuple(
            _Subject(
                subject=subject,
                workbench=key[0],
                episodes=_about(key, batch),
                earlier=_about(key, framed_earlier),
                facts=_about(key, framed_facts),
                forgotten=_about(key, [gone.fact for gone in framed_forgotten]),
            )
            for key, subject in subjects.items()
        ),
        episodes=tuple(
            _FramedEpisode(
                node=episode.node,
                date=episode.date,
                description=episode.description,
                subjects=episode.subjects,
                body=episode.body,
                statements=episode.statements,
            )
            for episode in batch
        ),
        earlier=tuple(
            _FramedEarlierEpisode(
                node=episode.node,
                date=episode.date,
                description=episode.description,
                subjects=episode.subjects,
            )
            for episode in framed_earlier
        ),
        facts=tuple(_framed_fact(fact) for fact in framed_facts),
        forgotten=tuple(
            _FramedForgottenFact(
                node=gone.fact.node,
                date=gone.fact.date,
                description=gone.fact.description,
                subjects=gone.fact.subjects,
                sources=gone.fact.sources,
                forgotten_on=gone.forgotten_on,
            )
            for gone in framed_forgotten
        ),
    )


def _framed_fact(fact: Fact) -> _FramedFact:
    return _FramedFact(
        node=fact.node,
        date=fact.date,
        description=fact.description,
        subjects=fact.subjects,
        body=fact.body,
        sources=fact.sources,
    )


#: A batch subject: the workbench of the episode it came from and the subject casefolded.
type _Key = tuple[str | None, str]


def _keys(node: Episode | Fact) -> set[_Key]:
    return {(node.workbench, subject.casefold()) for subject in node.subjects}


def _shared(subjects: Collection[_Key], node: Episode | Fact) -> int:
    """How many of the batch *subjects* *node* is on."""
    return sum(key in subjects for key in _keys(node))


def _ranked[N: (Episode, Fact)](subjects: Collection[_Key], nodes: list[N]) -> list[N]:
    """The *nodes* on any of the batch *subjects*, those on the most first, then the newest."""
    return sorted(
        (node for node in nodes if _shared(subjects, node)),
        key=lambda node: (_shared(subjects, node), node.date, node.node),
        reverse=True,
    )


def _about(key: _Key, nodes: list[Episode] | list[Fact]) -> tuple[NodeId, ...]:
    return tuple(node.node for node in nodes if key in _keys(node))


def _turn_frame(log: EventLog, thread_id: UUID, turn_id: UUID) -> _ConsolidationFrame:
    """The frame this turn's code step returned, which the event log keeps across a restart."""
    payloads = [event.payload for event in log.turn_events(turn_id) if event.thread_id == thread_id]
    if any(isinstance(payload, MemoryConsolidated) for payload in payloads):
        raise ConsolidationRefused("Nothing was written. This turn already covered its batch.")
    return _FRAME.validate_json(
        next(payload.output for payload in payloads if isinstance(payload, ToolResult))
    )


def _write(
    graph: GraphStore,
    frame: _ConsolidationFrame,
    facts: tuple[LearnedFact, ...],
    thread_id: UUID,
    learned_on: date,
) -> _Consolidated:
    """Write *facts*, skipping each that takes the place of a framed fact changed since."""
    nodes = graph.nodes()
    episodes = {node.node: node for node in nodes if isinstance(node, Episode)}
    live = {node.node: node for node in nodes if isinstance(node, Fact)}
    changed = [
        framed
        for framed in frame.facts
        if framed.node not in live or _framed_fact(live[framed.node]) != framed
    ]
    replacing = {
        fact: [
            framed.node
            for framed in changed
            if set(fact.sources) & set(framed.sources) or framed.node in fact.supersedes
        ]
        for fact in facts
    }
    kept = [fact for fact in facts if not replacing[fact]]
    forgotten = graph.forgotten_facts()
    framed_facts = {framed.node for framed in frame.facts}
    framed_forgotten = {gone.node for gone in frame.forgotten}
    refusals = [
        f'Fact "{fact.description}" supersedes "{node}", which the user forgot.'
        if node in framed_forgotten
        else f'Fact "{fact.description}" supersedes "{node}", which is no fact this frame shows.'
        for fact in facts
        for node in fact.supersedes
        if node not in framed_facts
    ]
    for fact in kept:
        cited = [episodes[source] for source in fact.sources if source in episodes]
        standing = _written_standing(fact, _hand_marked(fact, live))
        if len(set(fact.sources)) < MIN_SOURCES and not (standing and fact.quote is not None):
            refusals.append(f'Fact "{fact.description}" cites fewer than {MIN_SOURCES} episodes.')
        elif fact.quote is not None and any(_off_the_instance(episode) for episode in cited):
            refusals.append(
                f'Standing fact "{fact.description}" cites an episode of a factory run or one '
                "marked with a workbench."
            )
        elif fact.quote is not None and not any(
            fact.quote in episode.statements for episode in cited
        ):
            refusals.append(
                f'Standing fact "{fact.description}" quotes no statement its source episodes '
                "record."
            )
        elif any(_writes_back(fact, gone, episodes) for gone in forgotten):
            refusals.append(
                f'Fact "{fact.description}" writes back a forgotten fact '
                "and cites no episode recorded after the forget."
            )
        for source in fact.sources:
            if source not in frame.citable:
                refusals.append(f'Source "{source}" is outside the batch.')
            elif source not in episodes:
                refusals.append(f'Source "{source}" is not an episode.')
    if refusals:
        raise ConsolidationRefused(" ".join(("Nothing was written.", *refusals)))
    written = [_learned(fact, live, episodes, thread_id, learned_on) for fact in kept]
    for fact in written:
        graph.remember(fact)
    uncovered = {source for fact in facts if replacing[fact] for source in fact.sources}
    return _Consolidated(
        facts=tuple(fact.node for fact in written),
        episodes=tuple(episode for episode in frame.batch if episode not in uncovered),
        changed=tuple(dict.fromkeys(node for nodes in replacing.values() for node in nodes)),
        standing=tuple(fact.description for fact in written if fact.standing),
    )


def _learned(
    fact: LearnedFact,
    live: dict[NodeId, Fact],
    episodes: dict[NodeId, Episode],
    thread_id: UUID,
    learned_on: date,
) -> Fact:
    """The fact *fact* writes, standing when it quotes a statement, unless a fact it supersedes
    holds a mark the user set by hand, which it keeps."""
    marked = _hand_marked(fact, live)
    return Fact(
        node=new_node_id(learned_on, fact.description),
        date=learned_on,
        description=fact.description,
        subjects=fact.subjects,
        body=fact.body,
        thread=thread_id,
        sources=fact.sources,
        workbench=_shared_workbench(episodes[source] for source in fact.sources),
        supersedes=fact.supersedes,
        standing=_written_standing(fact, marked),
        quote=fact.quote,
        marked_by_hand=marked is not None,
    )


def _hand_marked(fact: LearnedFact, live: dict[NodeId, Fact]) -> Fact | None:
    """The newest live fact *fact* supersedes whose standing mark the user set by hand."""
    superseded = (live[node] for node in fact.supersedes if node in live)
    by_hand = [old for old in superseded if old.marked_by_hand]
    return max(by_hand, key=lambda old: (old.date, old.node)) if by_hand else None


def _written_standing(fact: LearnedFact, marked: Fact | None) -> bool:
    """Whether *fact* is written standing: as the user's *marked* fact is, or when it quotes."""
    return fact.quote is not None if marked is None else marked.standing


def _off_the_instance(episode: Episode) -> bool:
    """Whether *episode* recaps a factory run or work on a workbench, not the user's own turn."""
    return isinstance(episode.recaps, RecappedRun) or episode.workbench is not None


def _shared_workbench(sources: Iterable[Episode]) -> str | None:
    """The workbench every one of *sources* came from, or None when they came from several or
    from none."""
    workbenches = {source.workbench for source in sources}
    return workbenches.pop() if len(workbenches) == 1 else None


def _writes_back(fact: LearnedFact, gone: ForgottenFact, episodes: dict[NodeId, Episode]) -> bool:
    """Whether *fact* relearns *gone*, from its sources or its quote, with nothing recorded since
    the forget.

    A tombstone with no forget day lets no episode count as recorded after it.
    """
    same_quote = (
        fact.quote is not None
        and gone.fact.quote is not None
        and (quoted(fact.quote, [gone.fact.quote]) or quoted(gone.fact.quote, [fact.quote]))
    )
    if not (set(fact.sources) & set(gone.fact.sources) or same_quote):
        return False
    return not any(
        gone.forgotten_on is not None
        and source in episodes
        and episodes[source].date > gone.forgotten_on
        for source in fact.sources
    )
