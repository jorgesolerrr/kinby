"""Answer a client's reads and writes of the knowledge graph."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from kinby.contracts import (
    MemoryAddCommand,
    MemoryCorrectCommand,
    MemoryForgetCommand,
    MemoryForgetResult,
    MemoryListCommand,
    MemoryListResult,
    MemoryOpenCommand,
    MemoryOpenResult,
    MemoryRecalled,
    MemorySearchCommand,
    MemorySearchHit,
    MemorySearchResult,
    MemoryStandingSetCommand,
    MemoryWriteResult,
    NodeId,
    NodeKind,
    NodeSource,
    NodeSummary,
)
from kinby.core.errors import (
    EpisodeUnchangeable,
    InvalidFact,
    InvalidMemoryNode,
    MemoryNodeNotFound,
    PermissionDenied,
)
from kinby.core.events import EventLog
from kinby.memory import (
    Episode,
    Fact,
    GraphStore,
    InvalidNodeId,
    MemoryNode,
    NodeNotFound,
    RecappedTurn,
    standing_facts,
)
from kinby.memory.facade import new_node_id


class InstanceMemory:
    """The instance's knowledge graph as clients read and write it.

    A write goes straight to the graph: it passes no gate and appends nothing to a thread. A
    factory run's step that searches or opens it records its recall on the run's thread.
    """

    def __init__(
        self, graph: GraphStore, clock: Callable[[], datetime], event_log: EventLog
    ) -> None:
        self._graph = graph
        self._clock = clock
        self._event_log = event_log

    async def list(self, command: MemoryListCommand) -> MemoryListResult:
        """One page of the live nodes the command's filters match, newest first."""
        below = None if command.cursor is None else _sort_key(command.cursor)
        subject = None if command.subject is None else command.subject.casefold()
        matches = [
            memory
            for memory in self._graph.nodes(
                command.query, after=command.after, before=command.before
            )
            if (command.kind is None or _kind(memory) is command.kind)
            and (subject is None or subject in (named.casefold() for named in memory.subjects))
            and (below is None or (memory.date, memory.node) < below)
        ]
        page = matches[: command.limit]
        left_out = self._left_out(page)
        return MemoryListResult(
            items=[_summary(memory, left_out) for memory in page],
            cursor=page[-1].node if len(matches) > command.limit else None,
        )

    async def search(self, command: MemorySearchCommand) -> MemorySearchResult:
        hits = self._graph.recall(
            command.query,
            after=command.after,
            before=command.before,
            workbench=command.workbench,
        )
        await self._recalled(command, tuple(hit.node for hit in hits))
        return MemorySearchResult(
            hits=[
                MemorySearchHit(node=hit.node, date=hit.date, description=hit.description)
                for hit in hits
            ]
        )

    async def open(self, command: MemoryOpenCommand) -> MemoryOpenResult:
        with _refusals():
            memory = self._graph.open(command.node)
        if command.workbench is not None and memory.workbench not in (None, command.workbench):
            raise PermissionDenied(f'Graph node "{command.node}" is marked with another workbench.')
        await self._recalled(command, (memory.node,))
        thread, turn, run = _origin(memory)
        return MemoryOpenResult(
            **_summary(memory, self._left_out([memory])).model_dump(),
            body=memory.body,
            thread=thread,
            turn=turn,
            run=run,
            tools=list(memory.tools) if isinstance(memory, Episode) else None,
        )

    async def add(self, command: MemoryAddCommand) -> MemoryWriteResult:
        return MemoryWriteResult(node=self._graph.remember(self._user_fact(command)))

    async def correct(self, command: MemoryCorrectCommand) -> MemoryWriteResult:
        """Write the corrected fact, then tombstone the one it replaces."""
        replaced = self._fact(command.node)
        corrected = self._graph.remember(self._user_fact(command))
        self._graph.forget(replaced.node, self._today())
        return MemoryWriteResult(node=corrected)

    async def set_standing(self, command: MemoryStandingSetCommand) -> MemoryWriteResult:
        """Mark the fact standing, or clear the mark, by hand, in its own file."""
        fact = self._fact(command.node)
        marked = replace(fact, standing=command.standing, marked_by_hand=True)
        return MemoryWriteResult(node=self._graph.remember(marked))

    def _fact(self, node: NodeId) -> Fact:
        with _refusals():
            memory = self._graph.open(node)
        if isinstance(memory, Episode):
            raise EpisodeUnchangeable(f'Graph node "{node}" is an episode.')
        return memory

    async def forget(self, command: MemoryForgetCommand) -> MemoryForgetResult:
        with _refusals():
            self._graph.open(command.node)
        self._graph.forget(command.node, self._today())
        return MemoryForgetResult()

    def _left_out(self, shown: Sequence[MemoryNode]) -> frozenset[NodeId]:
        """The standing facts the budget leaves out, read only when *shown* holds a standing one."""
        if any(isinstance(memory, Fact) and memory.standing for memory in shown):
            return standing_facts(self._graph).left_out
        return frozenset()

    async def _recalled(
        self, command: MemorySearchCommand | MemoryOpenCommand, nodes: tuple[NodeId, ...]
    ) -> None:
        """Record the recall of *nodes* on the thread of the run whose step searched or opened."""
        if command.run_id is None or not nodes:
            return
        await self._event_log.append(
            command.run_id,
            uuid4(),
            MemoryRecalled(nodes=nodes, step=command.step, attempt=command.attempt),
        )

    def _today(self) -> date:
        return self._clock().astimezone(UTC).date()

    def _user_fact(self, command: MemoryAddCommand) -> Fact:
        """The fact *command* describes, dated today and belonging to no thread."""
        description = command.description.strip()
        if not description:
            raise InvalidFact({"description": "Describe the fact."})
        today = self._today()
        return Fact(
            node=new_node_id(today, description),
            date=today,
            description=description,
            subjects=tuple(command.subjects),
            body=command.body,
            thread=None,
            added_by_user=True,
        )


def _sort_key(cursor: NodeId) -> tuple[date, NodeId]:
    """Where *cursor* sorts. A node id begins with the date the node was recorded on."""
    try:
        return date.fromisoformat(cursor[:10]), cursor
    except ValueError as exc:
        raise InvalidMemoryNode(f'Invalid cursor "{cursor}".') from exc


@contextmanager
def _refusals() -> Iterator[None]:
    """Report the graph's refusals as the contract errors a client reads."""
    try:
        yield
    except NodeNotFound as exc:
        raise MemoryNodeNotFound(str(exc)) from exc
    except InvalidNodeId as exc:
        raise InvalidMemoryNode(str(exc)) from exc


def _summary(memory: MemoryNode, left_out: frozenset[NodeId]) -> NodeSummary:
    """*memory*'s summary, where *left_out* holds the standing facts the budget leaves out."""
    fact = memory if isinstance(memory, Fact) else None
    return NodeSummary(
        node=memory.node,
        kind=_kind(memory),
        date=memory.date,
        description=memory.description,
        subjects=list(memory.subjects),
        source=_source(memory),
        standing=fact is not None and fact.standing,
        quote=None if fact is None else fact.quote,
        marked_by_hand=fact is not None and fact.marked_by_hand,
        left_out=memory.node in left_out,
    )


def _origin(memory: MemoryNode) -> tuple[UUID | None, UUID | None, UUID | None]:
    """The thread, turn and factory run *memory* came from, where it has them."""
    if isinstance(memory, Fact):
        return memory.thread, None, None
    if isinstance(memory.recaps, RecappedTurn):
        return memory.recaps.thread, memory.recaps.turn, None
    return None, None, memory.recaps.run


def _kind(memory: MemoryNode) -> NodeKind:
    return NodeKind.EPISODE if isinstance(memory, Episode) else NodeKind.FACT


def _source(memory: MemoryNode) -> NodeSource:
    if isinstance(memory, Episode):
        return NodeSource.RECAP
    return NodeSource.USER if memory.added_by_user else NodeSource.AGENT
