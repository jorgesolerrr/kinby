"""Expose the memory facade as core model tools."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import date

from pydantic import JsonValue, StrictBool

from kinby.contracts import NodeId
from kinby.core.clock import utc_today
from kinby.memory.facade import (
    Episode,
    Fact,
    Memory,
    MemoryHit,
    RecappedRun,
    RecappedTurn,
    new_node_id,
)
from kinby.plugins.tools import Tool, ToolContext, tool


def memory_tools(
    memory: Memory,
    *,
    today: Callable[[], date] = utc_today,
) -> tuple[Tool, ...]:
    """Build the core tools for one memory facade."""

    @tool(write=False)
    async def memory_search(
        query: str,
        after: date | None = None,
        before: date | None = None,
        *,
        context: ToolContext,
    ) -> str:
        """Search facts for any query word, best match first; after or before adds the episodes."""
        hits = memory.recall(query, after=after, before=before)
        if hits:
            await context.report_recall(tuple(hit.node for hit in hits))
        return hits_json(hits)

    @tool(write=False)
    async def memory_open(node: NodeId, context: ToolContext) -> str:
        """Open one memory node by the id returned from memory_search."""
        opened = open_memory(memory, node)
        await context.report_recall((node,))
        return opened

    @tool(write=True)
    def remember(
        description: str,
        subjects: tuple[str, ...],
        body: str,
        quote: str | None = None,
        replaces: NodeId | None = None,
        *,
        standing: StrictBool = False,
        context: ToolContext,
    ) -> str:
        """Remember a fact from this thread. A standing one applies to any task; quote the user."""
        replaced = None if replaces is None else memory.open(replaces)
        if isinstance(replaced, Episode):
            raise ValueError(f'Memory node "{replaces}" is an episode, not a fact.')
        by_hand = replaced is not None and replaced.marked_by_hand
        # The gate checked the quote only if this call said standing, which the mark would grant.
        if by_hand and replaced.standing and not standing:
            raise ValueError(
                f'"{replaced.node}" is standing. To replace it, set standing and quote the user.'
            )
        learned_on = today()
        node = memory.remember(
            Fact(
                node=new_node_id(learned_on, description),
                date=learned_on,
                thread=context.thread_id,
                description=description,
                subjects=subjects,
                body=body,
                supersedes=() if replaced is None else (replaced.node,),
                standing=replaced.standing if by_hand else standing,
                # Nothing checked the quote of a call that was not standing.
                quote=quote if standing else None,
                marked_by_hand=by_hand,
            )
        )
        written: dict[str, object] = {"node": node}
        if replaced is not None:
            written["replaced"] = {
                "node": replaced.node,
                "description": replaced.description,
                "body": replaced.body,
            }
        return json.dumps(written, ensure_ascii=False)

    remember = replace(remember, remember=True, check=_standing_needs_a_quote)

    @tool(write=True)
    def forget(node: NodeId) -> str:
        """Forget one memory node by the id returned from memory_search."""
        memory.forget(node, today())
        return f'Forgot memory node "{node}".'

    return memory_search, memory_open, remember, forget


def _standing_needs_a_quote(arguments: Mapping[str, JsonValue]) -> str | None:
    quote = arguments.get("quote")
    if arguments.get("standing") is True and not (isinstance(quote, str) and quote.strip()):
        return "A standing fact needs a quote: the user's own words it stands on."
    return None


def hits_json(hits: tuple[MemoryHit, ...]) -> str:
    """The hits of a memory search as JSON, for the model and for a coding session's shell."""
    return json.dumps(
        [
            {
                "node": hit.node,
                "date": hit.date.isoformat(),
                "description": hit.description,
            }
            for hit in hits
        ],
        ensure_ascii=False,
    )


def open_memory(memory: Memory, node: NodeId) -> str:
    """One memory node's body as JSON, for the model and for a coding session's shell."""
    found = memory.open(node)
    opened: dict[str, object] = {
        "node": found.node,
        "body": found.body,
    }
    match found:
        case Episode(recaps=RecappedTurn(turn=turn), tools=tools):
            opened |= {"turn": str(turn), "tools": list(tools)}
        case Episode(recaps=RecappedRun(run=run), tools=tools):
            opened |= {"run": str(run), "tools": list(tools)}
    return json.dumps(opened, ensure_ascii=False)
