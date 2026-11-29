"""Keep one-shot reminders in the instance database and read their due instants (ADR 0136)."""

import re
from collections.abc import Collection, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from kinby.contracts import (
    Event,
    EventType,
    NotificationRaised,
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderDelay,
    ReminderListCommand,
    ReminderListResult,
    ReminderOrigin,
    ReminderStatus,
    ReminderSummary,
    ReminderTurnOutcome,
    ReminderUpdateCommand,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnStarted,
)
from kinby.core.errors import ReminderNotFound, ReminderRefused
from kinby.core.events import EventLog
from kinby.instance.database import open_database

_COLUMNS = (
    "id, prompt, title, target_thread_id, due_at, timezone, created_at, status, fired_at, "
    "fired_thread_id, fired_turn_id, failure_reason"
)
_DELAY = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
#: The events unnotified_failures folds.
FAILURE_EVENTS = frozenset(
    {EventType.TURN_STARTED, EventType.TURN_FAILED, EventType.NOTIFICATION_RAISED}
)


class ReminderStore:
    """Each reminder's row. How a fired one's turn closed is read from its events."""

    def __init__(self, state_dir: Path, log: EventLog) -> None:
        self._db = open_database(state_dir)
        self._log = log

    def close(self) -> None:
        self._db.close()

    def create(
        self,
        command: ReminderCreateCommand,
        *,
        zone: ZoneInfo,
        now: datetime,
        thread_id: UUID | None = None,
    ) -> ReminderSummary:
        zone = _zone(command.timezone) if command.timezone is not None else zone
        due_at = due_instant(command.when, zone, now)
        reminder_id = uuid4()
        self._db.execute(
            f"INSERT INTO reminders ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, "
            "NULL)",
            (
                str(reminder_id),
                command.prompt,
                command.title,
                None if thread_id is None else str(thread_id),
                _stored(due_at),
                zone.key,
                _stored(now),
                ReminderStatus.PENDING,
            ),
        )
        return self.reminder(reminder_id)

    def update(
        self, command: ReminderUpdateCommand, *, zone: ZoneInfo, now: datetime
    ) -> ReminderSummary:
        """Change the pending reminder. A new time reads as on create, in *zone* unless the
        command names one."""
        reminder = self._pending(command.id)
        prompt = command.prompt or reminder.prompt
        title = command.title or reminder.title
        if command.when is None:
            due_at, timezone = reminder.due_at, reminder.timezone
        else:
            zone = _zone(command.timezone) if command.timezone is not None else zone
            due_at, timezone = due_instant(command.when, zone, now), zone.key
        self._db.execute(
            "UPDATE reminders SET prompt = ?, title = ?, due_at = ?, timezone = ? WHERE id = ?",
            (prompt, title, _stored(due_at), timezone, str(command.id)),
        )
        return self.reminder(command.id)

    def cancel(self, command: ReminderCancelCommand) -> ReminderSummary:
        self._pending(command.id)
        self._db.execute(
            "UPDATE reminders SET status = ? WHERE id = ?",
            (ReminderStatus.CANCELLED, str(command.id)),
        )
        return self.reminder(command.id)

    def list(self, command: ReminderListCommand) -> ReminderListResult:
        rows = self._db.execute(
            f"SELECT {_COLUMNS} FROM reminders WHERE ? OR status = ? ORDER BY due_at",
            (command.closed, ReminderStatus.PENDING),
        )
        return ReminderListResult(reminders=[self._summary(*row) for row in rows])

    def next_ready(self, now: datetime, busy: Collection[UUID]) -> ReminderSummary | None:
        """The soonest pending reminder due by *now* that wakes in no thread of *busy*."""
        rows = self._db.execute(
            f"SELECT {_COLUMNS} FROM reminders WHERE status = ? AND due_at <= ? ORDER BY due_at",
            (ReminderStatus.PENDING, _stored(now)),
        )
        reminders = (self._summary(*row) for row in rows)
        return next((reminder for reminder in reminders if reminder.thread_id not in busy), None)

    def next_due(self, busy: Collection[UUID]) -> datetime | None:
        """When the soonest pending reminder that wakes in no thread of *busy* comes due."""
        rows = self._db.execute(
            "SELECT target_thread_id, due_at FROM reminders WHERE status = ? ORDER BY due_at",
            (ReminderStatus.PENDING,),
        )
        busy_ids = {str(thread_id) for thread_id in busy}
        return next(
            (datetime.fromisoformat(due_at) for thread, due_at in rows if thread not in busy_ids),
            None,
        )

    def claim(self, reminder_id: UUID, thread_id: UUID, turn_id: UUID, now: datetime) -> None:
        """Mark the reminder fired into *turn_id*, before its turn starts: it fires at most once."""
        claimed = self._db.execute(
            "UPDATE reminders SET status = ?, fired_at = ?, fired_thread_id = ?, fired_turn_id = ? "
            "WHERE id = ? AND status = ?",
            (
                ReminderStatus.FIRED,
                _stored(now),
                str(thread_id),
                str(turn_id),
                str(reminder_id),
                ReminderStatus.PENDING,
            ),
        )
        if claimed.rowcount == 0:
            raise ReminderRefused(f'Reminder "{reminder_id}" is no longer pending.')

    def fail(self, reminder_id: UUID, reason: str) -> None:
        self._db.execute(
            "UPDATE reminders SET status = ?, failure_reason = ? WHERE id = ? AND status = ?",
            (ReminderStatus.FAILED, reason, str(reminder_id), ReminderStatus.PENDING),
        )

    def reminder(self, reminder_id: UUID) -> ReminderSummary:
        row = self._db.execute(
            f"SELECT {_COLUMNS} FROM reminders WHERE id = ?", (str(reminder_id),)
        ).fetchone()
        if row is None:
            raise ReminderNotFound(f'Reminder "{reminder_id}" was not found.')
        return self._summary(*row)

    def _pending(self, reminder_id: UUID) -> ReminderSummary:
        reminder = self.reminder(reminder_id)
        if reminder.status is not ReminderStatus.PENDING:
            raise ReminderRefused(
                f'Reminder "{reminder_id}" is {reminder.status}, so it can no longer change.'
            )
        return reminder

    def _summary(
        self,
        reminder_id: str,
        prompt: str,
        title: str | None,
        thread_id: str | None,
        due_at: str,
        timezone: str,
        created_at: str,
        status: str,
        fired_at: str | None,
        fired_thread_id: str | None,
        fired_turn_id: str | None,
        failure_reason: str | None,
    ) -> ReminderSummary:
        due = datetime.fromisoformat(due_at)
        outcome, completed_at = (
            (None, None) if fired_turn_id is None else self._closing(UUID(fired_turn_id))
        )
        return ReminderSummary(
            id=UUID(reminder_id),
            prompt=prompt,
            title=title,
            thread_id=None if thread_id is None else UUID(thread_id),
            due_at=due,
            local_due_at=due.astimezone(ZoneInfo(timezone)),
            timezone=timezone,
            created_at=datetime.fromisoformat(created_at),
            status=ReminderStatus(status),
            fired_at=None if fired_at is None else datetime.fromisoformat(fired_at),
            fired_thread_id=None if fired_thread_id is None else UUID(fired_thread_id),
            fired_turn_id=None if fired_turn_id is None else UUID(fired_turn_id),
            failure_reason=failure_reason,
            outcome=outcome,
            completed_at=completed_at,
        )

    def _closing(self, turn_id: UUID) -> tuple[ReminderTurnOutcome | None, datetime | None]:
        """How the turn closed and when, or Nones while it runs."""
        for event in self._log.turn_events(turn_id):
            match event.payload:
                case TurnCompleted():
                    return ReminderTurnOutcome.COMPLETED, event.timestamp
                case TurnFailed():
                    return ReminderTurnOutcome.FAILED, event.timestamp
                case TurnInterrupted():
                    return ReminderTurnOutcome.INTERRUPTED, event.timestamp
        return None, None


def due_instant(when: ReminderDelay | datetime, zone: ZoneInfo, now: datetime) -> datetime:
    """The UTC instant a delay *when* after *now*, or the at *when*, a local one read in
    *zone*."""
    try:
        if not isinstance(when, datetime):
            due = now + _duration(when)
        elif when.tzinfo is None:
            due = _local(when, zone)
        else:
            due = when
        # Read in the zone it shows in before it is stored, so every summary can show it.
        local = due.astimezone(zone)
        if due <= now:
            raise ReminderRefused(
                f"{local:%Y-%m-%d %H:%M %Z} is not after the current time, "
                f"{now.astimezone(zone):%Y-%m-%d %H:%M %Z}."
            )
        return due.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        named = when.isoformat() if isinstance(when, datetime) else when
        raise ReminderRefused(f'"{named}" is past the times a reminder can come due at.') from exc


def unnotified_failures(events: Iterable[Event]) -> list[tuple[Event, str]]:
    """The closing event and failure of each reminder turn that failed, when no notification
    has followed in its turn yet."""
    reminder_turns: set[UUID] = set()
    failures: dict[UUID, tuple[Event, str]] = {}
    for event in events:
        match event.payload:
            case TurnStarted(origin=ReminderOrigin()):
                reminder_turns.add(event.turn_id)
            case TurnFailed(message=reason) if event.turn_id in reminder_turns:
                failures[event.turn_id] = event, reason
            case NotificationRaised():
                failures.pop(event.turn_id, None)
    return list(failures.values())


def _duration(delay: ReminderDelay) -> timedelta:
    match = _DELAY.fullmatch(delay)
    if match is None or not delay:
        raise ReminderRefused(
            f'"{delay}" is no delay. Give days, hours, minutes and seconds in that order, '
            "such as 30m, 1h30m or 2d."
        )
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    duration = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if not duration:
        raise ReminderRefused(f'The delay "{delay}" is no time at all.')
    return duration


def _local(at: datetime, zone: ZoneInfo) -> datetime:
    """*at* on the wall clock of *zone*, the first of the two when the clocks repeat it."""
    if _exists(at, zone):
        return at.replace(tzinfo=zone)
    minute = timedelta(minutes=1)
    before = after = at.replace(second=0, microsecond=0)
    while not _exists(before, zone):
        before -= minute
    while not _exists(after, zone):
        after += minute
    raise ReminderRefused(
        f"{at:%Y-%m-%d %H:%M} does not exist in {zone.key}: the clocks skip from "
        f"{before + minute:%H:%M} to {after:%H:%M}. The nearest times that exist are "
        f"{before.replace(tzinfo=zone):%H:%M %Z} and {after.replace(tzinfo=zone):%H:%M %Z}."
    )


def _exists(local: datetime, zone: ZoneInfo) -> bool:
    aware = local.replace(tzinfo=zone)
    return aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) == local


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ReminderRefused(f'"{name}" is no IANA time zone.') from exc


def _stored(time: datetime) -> str:
    """*time* in UTC, in one format, so stored instants sort as text."""
    return time.astimezone(UTC).isoformat(timespec="microseconds")
