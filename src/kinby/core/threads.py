"""Keep thread identity available when no session process is running."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict  # noqa: TID251 - the store's file boundary

from kinby.contracts import (
    ApprovalRequested,
    Event,
    EventType,
    ModePinned,
    NotificationAccepted,
    NotificationRaised,
    NotificationRefused,
    Origin,
    PermissionMode,
    ReminderOrigin,
    RoutineName,
    RoutineOrigin,
    SignalReceived,
    TakeoverRequested,
    ThreadCreateResult,
    ThreadCursor,
    ThreadFilter,
    ThreadListCommand,
    ThreadListResult,
    ThreadStatus,
    ThreadSummary,
    ThreadTitled,
    TurnFailed,
    TurnStarted,
    UserOrigin,
    is_turn_closing,
)
from kinby.core.errors import ThreadNotFound
from kinby.instance.database import open_database
from kinby.instance.permissions import GatePolicy, constrain_mode

if TYPE_CHECKING:
    from kinby.core.events import EventReader

_COLUMNS = "id, title, created_at, archived"
#: The most characters a title taken from a thread's first message has.
TITLE_LENGTH = 60
#: The events recorded on a parked turn that are not its own next step.
_BESIDE_A_PARK = (NotificationRaised, NotificationAccepted, NotificationRefused, ThreadTitled)
#: The events a turn parks on.
PARKING_EVENTS = frozenset({EventType.APPROVAL_REQUESTED, EventType.TAKEOVER_REQUESTED})
_PARKED = frozenset({ThreadStatus.AWAITING_APPROVAL, ThreadStatus.AWAITING_TAKEOVER})
#: The events a thread's summary folds, but for its last activity and the turn it is parked on.
SUMMARY_EVENTS = frozenset(
    {
        EventType.MODE_PINNED,
        EventType.SIGNAL_RECEIVED,
        EventType.TURN_STARTED,
        EventType.TURN_COMPLETED,
        EventType.TURN_FAILED,
        EventType.TURN_INTERRUPTED,
        *PARKING_EVENTS,
        EventType.NOTIFICATION_RAISED,
        EventType.NOTIFICATION_REFUSED,
    }
)


class ThreadRecord(BaseModel):
    """What the store keeps of a thread. Its status and last activity come from its events."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    title: str | None
    created_at: datetime
    #: Records from before threads could be archived carry no flag.
    archived: bool = False


@dataclass(frozen=True)
class PendingApproval:
    event: Event
    request: ApprovalRequested


@dataclass(frozen=True)
class PendingTakeover:
    event: Event
    request: TakeoverRequested


class ThreadStore:
    """Each thread's record, which a rename or an archive changes."""

    def __init__(self, state_dir: Path) -> None:
        self._db = open_database(state_dir)

    def create(self, title: str | None) -> ThreadCreateResult:
        thread = ThreadRecord(id=uuid4(), title=title, created_at=datetime.now(UTC))
        self._db.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?)",
            (str(thread.id), thread.title, thread.created_at.isoformat(), thread.archived),
        )
        return ThreadCreateResult(id=thread.id, created_at=thread.created_at)

    def rename(self, thread_id: UUID, title: str) -> ThreadRecord:
        return self._change(thread_id, {"title": title})

    def archive(self, thread_id: UUID) -> ThreadRecord:
        return self._change(thread_id, {"archived": True})

    def unarchive(self, thread_id: UUID) -> ThreadRecord:
        return self._change(thread_id, {"archived": False})

    def threads(self) -> list[ThreadRecord]:
        """Each thread once, in the order they were created."""
        rows = self._db.execute(f"SELECT {_COLUMNS} FROM threads ORDER BY rowid")
        return [_record(*row) for row in rows]

    def thread(self, thread_id: UUID) -> ThreadRecord | None:
        row = self._db.execute(
            f"SELECT {_COLUMNS} FROM threads WHERE id = ?", (str(thread_id),)
        ).fetchone()
        return None if row is None else _record(*row)

    def exists(self, thread_id: UUID) -> bool:
        return self.thread(thread_id) is not None

    def _change(self, thread_id: UUID, update: Mapping[str, object]) -> ThreadRecord:
        """Record the thread again with *update*, unless it already reads that way."""
        thread = self.thread(thread_id)
        if thread is None:
            raise ThreadNotFound(f'Thread "{thread_id}" was not found.')
        changed = thread.model_copy(update=update)
        if changed != thread:
            self._db.execute(
                "UPDATE threads SET title = ?, archived = ? WHERE id = ?",
                (changed.title, changed.archived, str(thread_id)),
            )
        return changed


def _record(thread_id: str, title: str | None, created_at: str, archived: int) -> ThreadRecord:
    return ThreadRecord(
        id=UUID(thread_id),
        title=title,
        created_at=datetime.fromisoformat(created_at),
        archived=bool(archived),
    )


def first_message_title(message: str) -> str:
    """The message on one line, cut on a word boundary with an ellipsis when it runs long."""
    text = " ".join(message.split())
    if len(text) <= TITLE_LENGTH:
        return text
    # The ellipsis takes the last place, and a word ends where a space follows it. A first
    # word too long to fit is cut where it runs out of room.
    words = text[:TITLE_LENGTH].rsplit(" ", 1)
    head = words[0] if len(words) == 2 else text[: TITLE_LENGTH - 1]
    return f"{head}…"


def events_by_thread(
    threads: Iterable[ThreadRecord], events: Iterable[Event]
) -> dict[UUID, list[Event]]:
    """Each thread's events in order, leaving out the events of any thread not given."""
    grouped: dict[UUID, list[Event]] = {thread.id: [] for thread in threads}
    for event in events:
        if event.thread_id in grouped:
            grouped[event.thread_id].append(event)
    return grouped


def thread_list(
    threads: Sequence[ThreadRecord],
    reader: EventReader,
    policy: GatePolicy,
    command: ThreadListCommand,
) -> ThreadListResult:
    """Summarize each thread the command takes from its events, the most recently active first."""
    grouped = events_by_thread(threads, reader.events_of(SUMMARY_EVENTS))
    # Any next event of a parked turn ends the park, so a thread parked on one is read whole.
    for parking in reader.latest_in_open_turns(PARKING_EVENTS):
        if parking.thread_id in grouped:
            grouped[parking.thread_id] = [*reader.thread_events(parking.thread_id)]
    last_activity = reader.last_activity()
    summaries = [
        summary
        for thread in threads
        if is_in(
            summary := thread_summary(
                thread, grouped[thread.id], last_activity.get(thread.id), policy
            ),
            grouped[thread.id],
            command.filter,
        )
        and (command.routine is None or is_run_of(summary, command.routine))
        and (command.cursor is None or sort_key(summary) < sort_key(command.cursor))
    ]
    summaries.sort(key=sort_key, reverse=True)
    page = summaries[: command.limit]
    last = page[-1] if len(summaries) > len(page) else None
    cursor = (
        None if last is None else ThreadCursor(last_activity_at=last.last_activity_at, id=last.id)
    )
    return ThreadListResult(threads=page, ceiling=policy.ceiling, cursor=cursor)


def sort_key(thread: ThreadSummary | ThreadCursor) -> tuple[datetime, UUID]:
    return thread.last_activity_at, thread.id


def is_in(summary: ThreadSummary, events: Sequence[Event], thread_filter: ThreadFilter) -> bool:
    match thread_filter:
        case ThreadFilter.SIDEBAR:
            # Archiving never hides an approval or a takeover that waits on the user.
            return summary.status in _PARKED or (
                not summary.archived
                and (
                    isinstance(summary.origin, UserOrigin | ReminderOrigin)
                    or summary.status in {ThreadStatus.FAILED, ThreadStatus.AWAITING_REPLY}
                    or user_started_a_turn(events)
                )
            )
        case ThreadFilter.ARCHIVED:
            return summary.archived
        case ThreadFilter.ALL:
            return True


def is_run_of(summary: ThreadSummary, routine: RoutineName) -> bool:
    return isinstance(summary.origin, RoutineOrigin) and summary.origin.name == routine


def thread_summary(
    thread: ThreadRecord,
    events: Sequence[Event],
    last_activity_at: datetime | None,
    policy: GatePolicy,
) -> ThreadSummary:
    """The thread's summary, *last_activity_at* None while it has no events."""
    pinned = pinned_mode(events)
    pending = pending_approval(events)
    return ThreadSummary(
        id=thread.id,
        title=thread.title,
        created_at=thread.created_at,
        status=thread_status(events),
        last_activity_at=last_activity_at or thread.created_at,
        mode=constrain_mode(pinned or policy.mode, policy.ceiling),
        mode_pinned=pinned is not None,
        archived=thread.archived,
        origin=thread_origin(events),
        approval=None if pending is None else pending.request,
    )


def thread_origin(events: Sequence[Event]) -> Origin:
    """The origin of the thread's first turn, or of the delivery that will start it.

    A thread with no turn yet is the user's.
    """
    return next(
        (
            event.payload.origin
            for event in events
            if isinstance(event.payload, TurnStarted | SignalReceived)
        ),
        UserOrigin(),
    )


def user_started_a_turn(events: Sequence[Event]) -> bool:
    return any(
        isinstance(event.payload, TurnStarted) and isinstance(event.payload.origin, UserOrigin)
        for event in events
    )


def pinned_mode(events: Sequence[Event]) -> PermissionMode | None:
    """The mode the thread last pinned, before any ceiling applies."""
    return next(
        (event.payload.mode for event in reversed(events) if isinstance(event.payload, ModePinned)),
        None,
    )


def thread_status(events: Sequence[Event]) -> ThreadStatus:
    """What the thread's latest turn is doing, read from the thread's events in order."""
    started = next(
        (event for event in reversed(events) if isinstance(event.payload, TurnStarted)), None
    )
    if started is None:
        return ThreadStatus.IDLE
    match parked_on(events):
        case PendingApproval():
            return ThreadStatus.AWAITING_APPROVAL
        case PendingTakeover():
            return ThreadStatus.AWAITING_TAKEOVER
    closing = next(
        (
            event.payload
            for event in events
            if event.turn_id == started.turn_id and is_turn_closing(event.payload)
        ),
        None,
    )
    match closing:
        case None:
            return ThreadStatus.RUNNING
        case TurnFailed():
            return ThreadStatus.FAILED
        case _ if offers_options(events, started.turn_id):
            return ThreadStatus.AWAITING_REPLY
        case _:
            return ThreadStatus.IDLE


def offers_options(events: Sequence[Event], turn_id: UUID) -> bool:
    """Whether the turn raised a notification with options that the hub did not refuse. A reply
    starts the next turn, so the user has answered none of them. The options of an approval's
    notification answer the approval, not the closed turn."""
    offered = {
        event.sequence
        for event in events
        if event.turn_id == turn_id
        and isinstance(event.payload, NotificationRaised)
        and event.payload.options
        and event.payload.approval is None
    }
    refused = {
        event.payload.raised for event in events if isinstance(event.payload, NotificationRefused)
    }
    return bool(offered - refused)


def parked_on(events: Sequence[Event]) -> PendingApproval | PendingTakeover | None:
    """The approval or the takeover the thread's turn is parked on."""
    # Answering an approval or finishing a takeover appends nothing, so the resumed turn's own
    # next event is what ends the park. Events on any other turn, and the notifications and the
    # thread's title recorded while it waits, leave it standing.
    for index, event in reversed(list(enumerate(events))):
        payload = event.payload
        if not isinstance(payload, ApprovalRequested | TakeoverRequested):
            continue
        if any(
            later.turn_id == event.turn_id and not isinstance(later.payload, _BESIDE_A_PARK)
            for later in events[index + 1 :]
        ):
            return None
        if isinstance(payload, TakeoverRequested):
            return PendingTakeover(event, payload)
        return PendingApproval(event, payload)
    return None


def pending_approval(events: Sequence[Event]) -> PendingApproval | None:
    parked = parked_on(events)
    return parked if isinstance(parked, PendingApproval) else None


def pending_takeover(events: Sequence[Event]) -> PendingTakeover | None:
    parked = parked_on(events)
    return parked if isinstance(parked, PendingTakeover) else None
