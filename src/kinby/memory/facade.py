"""The interface shared by memory callers and feeds."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Protocol
from uuid import UUID, uuid7

from kinby.contracts import NodeId


@dataclass(frozen=True)
class MemoryHit:
    """A graph node description returned by recall."""

    node: NodeId
    date: date
    description: str


@dataclass(frozen=True)
class _MemoryNode:
    """Fields shared by opened knowledge graph records."""

    node: NodeId
    date: date
    description: str
    subjects: tuple[str, ...]
    body: str


@dataclass(frozen=True)
class Fact(_MemoryNode):
    """One opened, time-stamped fact. A fact the user added belongs to no thread."""

    thread: UUID | None
    added_by_user: bool = False
    #: The episodes dreaming learned the fact from. Empty on a fact remembered or added.
    sources: tuple[NodeId, ...] = ()
    #: The workbench its sources all came from. None on any other fact.
    workbench: str | None = None
    #: The facts consolidation or remember retired for this one, which stay hidden even once it
    #: is forgotten.
    supersedes: tuple[NodeId, ...] = ()
    #: Put in every instance turn's context, as far as the budget lets (ADR 0137).
    standing: bool = False
    #: The user's own words the fact stands on.
    quote: str | None = None
    #: The user set or cleared the standing mark, so the agent and dreaming leave it as it is.
    marked_by_hand: bool = False


@dataclass(frozen=True)
class RecappedTurn:
    """The turn an episode recaps, on its thread."""

    thread: UUID
    turn: UUID


@dataclass(frozen=True)
class RecappedRun:
    """The factory run stop an episode recaps."""

    run: UUID
    #: Which stop of the run it was.
    generation: int


@dataclass(frozen=True)
class Episode(_MemoryNode):
    """One opened record of a turn or a factory run stop, with its tool trace."""

    recaps: RecappedTurn | RecappedRun
    tools: tuple[str, ...]
    #: The workbench of the line whose run it recaps. None on a turn's or an older run's.
    workbench: str | None = None
    #: The preferences and personal details the user stated in the turn, in their own words.
    statements: tuple[str, ...] = ()


type MemoryNode = Fact | Episode


class Memory(Protocol):
    """Search, open, add, and forget long-term memory."""

    def recall(
        self,
        query: str,
        *,
        after: date | None = None,
        before: date | None = None,
        workbench: str | None = None,
    ) -> tuple[MemoryHit, ...]: ...

    def open(self, node: NodeId) -> MemoryNode: ...

    def remember(self, memory: MemoryNode) -> NodeId: ...

    def forget(self, node: NodeId, forgotten_on: date) -> None: ...


def new_node_id(recorded_on: date, description: str, key: UUID | None = None) -> NodeId:
    """Create a readable, chronologically sortable graph node id.

    The same *key* and *description* give the same id, so a node written again replaces itself.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", description.casefold()).strip("-")
    readable = (slug or "fact")[:64].rstrip("-")
    return NodeId(f"{recorded_on.isoformat()}-{(key or uuid7()).hex}-{readable}")
