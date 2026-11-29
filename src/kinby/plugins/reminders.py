"""The reminder tools: a turn schedules one-shot wakes on the instance clock (ADR 0136).

The tools write the reminder's row and do not wake the scheduler. It reads the row when the
turn closes or on its next poll, at most a minute on, so a new_thread reminder due sooner, made
in a turn that keeps running, can fire up to that late.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from uuid import UUID

from kinby.contracts import (
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderDelay,
    ReminderListCommand,
    ReminderUpdateCommand,
)
from kinby.core.clock import utc_now
from kinby.core.events import EventLog
from kinby.core.reminders import ReminderStore
from kinby.plugins.tools import Tool, ToolContext, tool


def reminder_tools(clock: Callable[[], datetime] = utc_now) -> tuple[Tool, ...]:
    """The reminder tools, which read the time from *clock*."""

    @tool(write=False)
    def reminder_list(*, closed: bool = False, context: ToolContext) -> str:
        """List pending reminders with the current local time and time zone. closed adds the
        fired, cancelled and failed ones."""
        zone = context.instance.manifest.routines.timezone
        with _store(context) as store:
            listed = store.list(ReminderListCommand(closed=closed))
        return json.dumps(
            {
                "now": clock().astimezone(zone).isoformat(),
                "timezone": zone.key,
                "reminders": listed.model_dump(mode="json", exclude_none=True)["reminders"],
            },
            ensure_ascii=False,
        )

    @tool(write=True, reminder=True)
    def reminder_create(
        prompt: str,
        delay: ReminderDelay | None = None,
        at: datetime | None = None,
        timezone: str | None = None,
        title: str | None = None,
        *,
        new_thread: bool = False,
        context: ToolContext,
    ) -> str:
        """Wake once later in this thread, or a fresh one with new_thread, with prompt as the
        turn's message. Give delay, like 30m or 1h30m, or an ISO-8601 at; one without an offset
        reads in timezone, else the instance's. The turn calls notify if the user should hear."""
        with _store(context) as store:
            reminder = store.create(
                ReminderCreateCommand(
                    prompt=prompt,
                    title=title,
                    delay=delay,
                    at=at,
                    timezone=timezone,
                    thread_id=None if new_thread else context.thread_id,
                ),
                zone=context.instance.manifest.routines.timezone,
                now=clock(),
            )
        return reminder.model_dump_json(exclude_none=True)

    @tool(write=True, reminder=True)
    def reminder_update(
        id: UUID,
        prompt: str | None = None,
        title: str | None = None,
        delay: ReminderDelay | None = None,
        at: datetime | None = None,
        timezone: str | None = None,
        *,
        context: ToolContext,
    ) -> str:
        """Reschedule a pending reminder, or change its prompt or title. What you leave out
        stays."""
        with _store(context) as store:
            reminder = store.update(
                ReminderUpdateCommand(
                    id=id, prompt=prompt, title=title, delay=delay, at=at, timezone=timezone
                ),
                zone=context.instance.manifest.routines.timezone,
                now=clock(),
            )
        return reminder.model_dump_json(exclude_none=True)

    @tool(write=True, reminder=True)
    def reminder_cancel(id: UUID, context: ToolContext) -> str:
        """Cancel a pending reminder."""
        with _store(context) as store:
            reminder = store.cancel(ReminderCancelCommand(id=id))
        return reminder.model_dump_json(exclude_none=True)

    return reminder_list, reminder_create, reminder_update, reminder_cancel


@contextmanager
def _store(context: ToolContext) -> Iterator[ReminderStore]:
    state_dir = context.instance.manifest.state_dir
    with closing(EventLog(state_dir)) as log, closing(ReminderStore(state_dir, log)) as store:
        yield store
