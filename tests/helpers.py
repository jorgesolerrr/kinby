import json
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Mapping
from contextlib import aclosing, closing
from datetime import UTC
from pathlib import Path
from typing import Any
from uuid import UUID

from kinby.contracts import (
    ContractModel,
    ErrorEnvelope,
    Event,
    EventType,
    PermissionMode,
    PromptVersion,
    RoutineName,
    Scope,
    StreamUpdate,
    SystemPrompt,
    TreeId,
)
from kinby.core.budgets import DailyBudget, DailyCost
from kinby.core.dispatcher import Dispatcher, TurnConfig
from kinby.core.events import EventLog
from kinby.core.snapshots import SnapshotError, SnapshotRef, WorkspaceDiff
from kinby.core.turn_metrics import UnpricedModel
from kinby.core.turns import (
    ApprovalAnswer,
    PreparedTurnRequest,
    TurnContext,
    TurnOutcome,
    TurnPreparation,
)
from kinby.instance import Budgets
from kinby.instance.database import open_database

GRAPH_EVENT_TIMEOUT: float = 5
_READ_ONLY = frozenset({Scope.THREAD_READ})
_DEFAULT_BUDGETS = Budgets()
_DEFAULT_DAILY_COST = DailyCost()


def fixed_turn_preparation(
    routine: RoutineName | None = None,
    /,
    *,
    model: str = "openai:gpt-5",
    budgets: Budgets = _DEFAULT_BUDGETS,
    daily_cost: DailyCost = _DEFAULT_DAILY_COST,
    unpriced_model: UnpricedModel | None = None,
) -> TurnPreparation:
    daily_budget = (
        DailyBudget(budgets.usd_per_day, daily_cost, unpriced_model)
        if budgets.usd_per_day is not None
        else None
    )
    return TurnPreparation(
        model=model,
        default_mode=PermissionMode.ASK,
        ceiling=PermissionMode.FULL_ACCESS,
        prompt_version=PromptVersion("123456789abc"),
        system_prompt=SystemPrompt("System prompt"),
        daily_budget=daily_budget,
        budgets=budgets,
    )


def fixed_permission_ceiling() -> PermissionMode:
    return PermissionMode.FULL_ACCESS


async def cannot_restore(
    self: object,
    thread_id: UUID,
    turn_id: UUID,
) -> PreparedTurnRequest | None:
    return None


def no_routines(self: object, name: RoutineName) -> PermissionMode | None:
    return None


async def does_not_park(
    self: object,
    turn: PreparedTurnRequest,
    answer: ApprovalAnswer,
    context: TurnContext,
) -> TurnOutcome:
    raise AssertionError("this runner does not park")


class FakeSnapshotStore:
    """Record the refs a turn asks to capture and hand back one tree id per call."""

    def __init__(self, *, failing: bool = False) -> None:
        self.refs: list[SnapshotRef] = []
        self.diffs: list[tuple[TreeId, TreeId]] = []
        self.restore_previews: list[TreeId] = []
        self.restored: list[TreeId] = []
        self.difference = WorkspaceDiff([], "")
        self.restore_difference = WorkspaceDiff([], "")
        self._failing = failing

    async def capture(self, ref: SnapshotRef) -> TreeId:
        self.refs.append(ref)
        if self._failing:
            raise SnapshotError("git add --all failed")
        return TreeId(f"{len(self.refs):040d}")

    async def diff(self, before: TreeId, after: TreeId) -> WorkspaceDiff:
        self.diffs.append((before, after))
        return self.difference

    async def preview_restore(self, tree: TreeId) -> WorkspaceDiff:
        self.restore_previews.append(tree)
        return self.restore_difference

    async def restore(self, tree: TreeId) -> None:
        self.restored.append(tree)


def turn_config_stub(build: Callable[[], TurnConfig]) -> Callable[..., Awaitable[TurnConfig]]:
    """Stand in for the boot step that opens a runner, a recap and a snapshot store."""

    async def configured(*args: object, **kwargs: object) -> TurnConfig:
        return build()

    return configured


async def thread_events(
    dispatcher: Dispatcher,
    payload: Mapping[str, object],
    scopes: Collection[Scope] = _READ_ONLY,
) -> AsyncGenerator[ContractModel]:
    """Open thread.subscribe through the dispatcher and hand back the items it streams."""
    stream = await dispatcher.subscribe("thread.subscribe", payload, scopes)
    assert not isinstance(stream, ErrorEnvelope)
    return stream.items


async def events_only(items: AsyncGenerator[Event | StreamUpdate]) -> AsyncGenerator[Event]:
    """A thread subscription's events, past the stream updates between them."""
    async with aclosing(items):
        async for item in items:
            if isinstance(item, Event):
                yield item


def every_event(event_log: EventLog) -> list[Event]:
    """Every event in the transcript store, in the order appended. The store itself has no such
    read: each reader asks for what it folds."""
    with event_log.reader() as reader:
        return list(reader.events_of(set(EventType)))


def write_events(state_dir: Path, records: Iterable[Mapping[str, Any]]) -> None:
    """Make *records* the transcript store's events, each an event as its JSON holds it. It stands
    in for history no append writes any more: an older payload, or a rewritten timestamp."""
    with closing(open_database(state_dir)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM events")
        db.execute("DELETE FROM heads")
        for record in records:
            thread_id, sequence, timestamp = (
                record["thread_id"],
                record["sequence"],
                record["timestamp"],
            )
            db.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
                (
                    thread_id,
                    sequence,
                    record["turn_id"],
                    record["payload"]["type"],
                    timestamp,
                    json.dumps(record["payload"]),
                ),
            )
            db.execute(
                "INSERT INTO heads VALUES (?, ?, ?) ON CONFLICT (thread_id)"
                " DO UPDATE SET sequence = excluded.sequence,"
                " last_activity_at = excluded.last_activity_at",
                (thread_id, sequence, timestamp),
            )


def historical_event_log(state_dir: Path, history: Iterable[Event]) -> EventLog:
    """The transcript store holding *history*, each event at its own timestamp and numbered in its
    thread as if appended in this order."""
    sequences: Counter[UUID] = Counter()

    def stored(event: Event) -> dict[str, Any]:
        sequences[event.thread_id] += 1
        return {
            **event.model_dump(mode="json"),
            "sequence": sequences[event.thread_id],
            "timestamp": event.timestamp.astimezone(UTC).isoformat(timespec="microseconds"),
        }

    write_events(state_dir, map(stored, history))
    return EventLog(state_dir)
