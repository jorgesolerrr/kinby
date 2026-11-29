"""Render the reminder contract for terminal clients."""

from typing import TextIO

from kinby.cli.client import ContractClient, format_error
from kinby.contracts import (
    REMINDER_CANCEL,
    REMINDER_CREATE,
    REMINDER_LIST,
    REMINDER_UPDATE,
    ErrorEnvelope,
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderListCommand,
    ReminderStatus,
    ReminderSummary,
    ReminderUpdateCommand,
)


async def show_reminders(
    command: ReminderListCommand, client: ContractClient, stdout: TextIO, stderr: TextIO
) -> int:
    result = await client.call(REMINDER_LIST, command)
    if isinstance(result, ErrorEnvelope):
        stderr.write(f"{format_error(result)}\n")
        return 1
    stdout.write("id\tdue\tstatus\tthread\toutcome\ttitle\n")
    for reminder in result.reminders:
        thread = reminder.fired_thread_id or reminder.thread_id or "new thread"
        summary = reminder.title or reminder.prompt.partition("\n")[0]
        stdout.write(
            f"{reminder.id}\t{_due(reminder)}\t{reminder.status}\t{thread}\t"
            f"{_outcome(reminder)}\t{summary}\n"
        )
    return 0


async def create_reminder(
    command: ReminderCreateCommand, client: ContractClient, stdout: TextIO, stderr: TextIO
) -> int:
    return _show_changed(await client.call(REMINDER_CREATE, command), stdout, stderr)


async def update_reminder(
    command: ReminderUpdateCommand, client: ContractClient, stdout: TextIO, stderr: TextIO
) -> int:
    return _show_changed(await client.call(REMINDER_UPDATE, command), stdout, stderr)


async def cancel_reminder(
    command: ReminderCancelCommand, client: ContractClient, stdout: TextIO, stderr: TextIO
) -> int:
    cancelled = await client.call(REMINDER_CANCEL, command)
    if isinstance(cancelled, ErrorEnvelope):
        stderr.write(f"{format_error(cancelled)}\n")
        return 1
    stdout.write(f"cancelled {cancelled.id}\n")
    return 0


def _show_changed(reminder: ReminderSummary | ErrorEnvelope, stdout: TextIO, stderr: TextIO) -> int:
    if isinstance(reminder, ErrorEnvelope):
        stderr.write(f"{format_error(reminder)}\n")
        return 1
    stdout.write(f"id: {reminder.id}\ndue: {_due(reminder)}\n")
    return 0


def _due(reminder: ReminderSummary) -> str:
    return f"{reminder.local_due_at.isoformat()} {reminder.timezone}"


def _outcome(reminder: ReminderSummary) -> str:
    if reminder.failure_reason is not None:
        return reminder.failure_reason
    if reminder.outcome is not None and reminder.completed_at is not None:
        return f"{reminder.outcome} {reminder.completed_at.isoformat()}"
    return "running" if reminder.status is ReminderStatus.FIRED else "none"
