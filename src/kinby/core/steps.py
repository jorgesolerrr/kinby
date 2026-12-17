"""What a workbench's steps share: running commands, calling a tool, what a check records, and
the bound on a step's result."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic
from typing import IO
from uuid import uuid4

from pydantic import JsonValue

from kinby.contracts import (
    CodeStepRun,
    Event,
    MessageCompleted,
    MessageStatus,
    StepEnding,
    StepResult,
    StepRunCommand,
    ToolCall,
)
from kinby.core.messages import with_messages
from kinby.plugins.errors import exception_message
from kinby.plugins.hooks import Hook, HookResult, NeedsHuman, StepEnd
from kinby.plugins.tools import Tool

#: Names one subprocess launch of a step in the environment of every process it starts.
_LAUNCH_ENV = "KINBY_LAUNCH"
#: How much of a failed or timed-out command's output its step's summary keeps, from the end.
_OUTPUT_TAIL = 2_000
#: How many bytes from the end of a command's output file are read to build its tail.
_OUTPUT_TAIL_BYTES = 64 * 1024
#: The longest summary a step result keeps.
_SUMMARY_CHARACTERS = 16_000
#: The largest step result a workbench sends, serialized. Far under the hub's frame limit.
_RESULT_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class ProcessExited:
    """A subprocess ran to completion before its deadline."""

    returncode: int
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ProcessTimedOut:
    """A subprocess was still running at its deadline, or crossed it before returning."""

    duration_ms: int


@dataclass(frozen=True, slots=True)
class ProcessStartError:
    """A subprocess could not be started."""

    message: str


type SubprocessOutcome = ProcessExited | ProcessTimedOut | ProcessStartError


def _proc_group_and_session(proc: Path) -> tuple[int, int] | None:
    """Return ``(pgrp, session)`` for a live Linux ``/proc/<pid>`` entry, or None."""
    with suppress(OSError, IndexError, ValueError):
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        return int(fields[2]), int(fields[3])
    return None


def _matches_leftover(proc: Path, pid: int, marker: bytes, pgid: int | None) -> bool:
    """True when *proc* belongs to the launch by env marker or surviving group/session."""
    with suppress(OSError):
        if marker in (proc / "environ").read_bytes().split(b"\0"):
            return True
    # Only match by group/session after the leader is gone (so /proc/<pgid> does not exist);
    # while any member stays in the group or session, Linux holds the PID and will not reuse it.
    if pgid is None or pid == pgid or Path(f"/proc/{pgid}").exists():
        return False
    ids = _proc_group_and_session(proc)
    return ids is not None and pgid in ids


def _kill_leftovers(launch: str, pgid: int | None) -> None:
    """Kill every process *launch* started that is still running.

    A command or coding client can start children in process groups of their own, and a server it
    starts can outlive it, so killing its group misses both. Each still carries the launch in its
    environment, and surviving members of a reaped leader's group or session still carry its
    *pgid* even if they cleared their environment. Only Linux has /proc to find them in.
    """
    marker = f"{_LAUNCH_ENV}={launch}".encode()
    self_pid = os.getpid()
    for proc in Path("/proc").glob("[0-9]*"):
        with suppress(OSError, ValueError):
            pid = int(proc.name)
            if pid == self_pid or not _matches_leftover(proc, pid, marker, pgid):
                continue
            pidfd = os.pidfd_open(pid)
            try:
                # Re-check after pinning the pidfd so a recycled PID is never signalled.
                if _matches_leftover(proc, pid, marker, pgid):
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            finally:
                os.close(pidfd)


async def _stop_process_tree(process: asyncio.subprocess.Process | None, launch: str) -> None:
    """Kill *process*'s group if it is still running, reap it, then kill any escaped leftovers.

    On Linux, numeric ``os.killpg`` is only called while *process* is unreaped, and surviving
    members of a reaped leader's group or session are killed through ``/proc`` and pidfd so a
    recycled process group ID is never signalled. Off Linux (where ``/proc`` is absent),
    ``os.killpg`` still runs after the leader is reaped.
    """
    pgid = None if process is None else process.pid
    try:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        elif process is not None and sys.platform != "linux":
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    finally:
        _kill_leftovers(launch, pgid)


async def run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    deadline: float | None,
    stdout: IO[bytes],
    stderr: IO[bytes] | int,
    stdin: IO[bytes] | None = None,
) -> SubprocessOutcome:
    """Run one subprocess in its own session until it exits or *deadline* passes.

    A unique ``KINBY_LAUNCH`` marker tags every descendant, and teardown kills both the process
    group and any escaped leftovers on exit, failure, timeout, or cancellation.
    """
    launch = uuid4().hex
    started = monotonic()
    process: asyncio.subprocess.Process | None = None
    launched = False
    timed_out = False
    try:
        async with asyncio.timeout_at(deadline):
            launched = True
            try:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=cwd,
                    env=dict(env) | {_LAUNCH_ENV: launch},
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    # Its own process group, so whatever the command starts is killed with it.
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                launched = False
                return ProcessStartError(str(exc))
            started = monotonic()
            await process.wait()
            # When launch crosses the deadline and the child has already exited, wait()
            # returns without yielding and the timeout callback never fires.
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                timed_out = True
    except TimeoutError:
        timed_out = True
    finally:
        if launched:
            await _stop_process_tree(process, launch)
    duration_ms = round((monotonic() - started) * 1000)
    if timed_out:
        return ProcessTimedOut(duration_ms=duration_ms)
    assert process is not None and process.returncode is not None
    return ProcessExited(returncode=process.returncode, duration_ms=duration_ms)


def last_message(events: Sequence[Event]) -> str:
    """What the agent said after its last tool call, in the messages it completed."""
    text = ""
    for event in with_messages(events):
        match event.payload:
            case MessageCompleted(text=said, status=MessageStatus.COMPLETED):
                text += said
            case ToolCall():
                text = ""
    return text.strip()


async def run_commands(
    commands: Sequence[str],
    timeout_seconds: int | None,
    workspace: Path,
    env: Mapping[str, str],
    redact: Callable[[str], str],
) -> StepResult:
    """Run each command in *workspace* without a shell, in *env*. The first that exits non-zero
    fails, and the tail of its output its summary keeps is cut once *redact* has redacted it.

    A command still running when *timeout_seconds* pass is killed with its process tree, and the
    step times out.
    """
    deadline = (
        None if timeout_seconds is None else asyncio.get_running_loop().time() + timeout_seconds
    )
    for command in commands:
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            return StepResult(
                ending=StepEnding.TIMED_OUT,
                summary=f"The commands ran past the step's timeout of {timeout_seconds}s.",
            )
        ended = await _run_command(command, workspace, env, deadline, timeout_seconds, redact)
        if ended is not None:
            return ended
    return StepResult(ending=StepEnding.CLEAN, summary="Every command exited with code 0.")


async def run_tool(
    tool: Tool,
    step: CodeStepRun,
    command: StepRunCommand,
    invoke: Callable[[dict[str, JsonValue]], Awaitable[object]],
) -> StepResult:
    """Invoke the code step's tool with the run's values that its parameters name, and its id.

    A mapping the tool returns is the result's values. A HookResult also names its outcome.
    """
    held = {**command.work_item, **command.results, "run_id": str(command.origin.run_id)}
    if step.summary is not None:
        # The factory's needs_human call: the step the run stopped at, and how it ended.
        held |= {"step": command.origin.step, "summary": step.summary}
    arguments: dict[str, JsonValue] = {
        name: value for name, value in held.items() if name in tool.runnable.args
    }
    try:
        returned = await invoke(arguments)
        if isinstance(returned, HookResult):
            return StepResult(
                ending=StepEnding.CLEAN,
                summary=returned.summary,
                outcome=returned.outcome,
                values=dict(returned.values),
            )
        if isinstance(returned, Mapping):
            return StepResult(ending=StepEnding.CLEAN, values=dict(returned))
    except Exception as exc:
        # Tools are user code. Whatever goes wrong fails the step, and says why.
        return step_failed(f'Tool "{step.call}" failed: {exception_message(exc)}')
    return StepResult(ending=StepEnding.CLEAN, summary="" if returned is None else str(returned))


async def recorded(
    found: Hook, result: StepResult, command: StepRunCommand, folder: Path
) -> StepResult:
    """The step's result with what its check *found* records reading the run's *folder*.

    A check that records nothing leaves the result as the step ended. The values it records join
    the step's, and an outcome it names replaces the step's. One that fails fails a step that
    ended clean and keeps any other ending. One that needs a human stops the run for them,
    however the step ended.
    """
    end = StepEnd(
        workspace=folder,
        ending=result.ending,
        work_item=command.work_item,
        results=command.results,
    )
    try:
        record = await found.record(end)
    except NeedsHuman as exc:
        reason = f'Check "{found.name}" stopped the run: {exception_message(exc)}'
        stopped = step_failed(reason, result)
        return stopped.model_copy(update={"ending": StepEnding.NEEDS_HUMAN, "resets_at": None})
    except Exception as exc:
        # Checks are user code. Whatever goes wrong fails the step, and says why.
        return step_failed(f'Check "{found.name}" failed: {exception_message(exc)}', result)
    if record is None:
        return result
    return result.model_copy(
        update={
            "outcome": result.outcome if record.outcome is None else record.outcome,
            "values": result.values | dict(record.values),
        }
    )


def bounded(result: StepResult) -> StepResult:
    """The result with a long summary cut to its start and its end. One still too large to
    send fails the step, and says how large it is."""
    if len(result.summary) > _SUMMARY_CHARACTERS:
        kept = _SUMMARY_CHARACTERS // 2
        cut = len(result.summary) - 2 * kept
        summary = f"{result.summary[:kept]}\n[{cut:,} characters cut]\n{result.summary[-kept:]}"
        result = result.model_copy(update={"summary": summary})
    size = len(result.model_dump_json().encode())
    if size > _RESULT_BYTES:
        return step_failed(
            f"The step's result is {size:,} bytes, over the {_RESULT_BYTES:,}-byte limit.", result
        )
    return result


def step_failed(reason: str, ended: StepResult | None = None) -> StepResult:
    """A failed result that says why, after the summary of the step as it *ended*.

    A step that ended otherwise than clean or asked keeps its ending, so a timeout is never tried
    again, and a limited one keeps when its plan window resets. An asked one fails, since the
    result keeps no ask. What the step spent, and the views it wrote, stay.
    """
    summary = reason if ended is None or not ended.summary else f"{ended.summary}\n{reason}"
    usage = ended.usage if ended is not None else None
    views = ended.views if ended is not None else []
    if ended is None or ended.ending in (StepEnding.CLEAN, StepEnding.ASKED):
        return StepResult(ending=StepEnding.FAILED, summary=summary, usage=usage, views=views)
    return StepResult(
        ending=ended.ending, summary=summary, resets_at=ended.resets_at, usage=usage, views=views
    )


def _read_tail(output: IO[bytes], redact: Callable[[str], str]) -> str:
    """The last ``_OUTPUT_TAIL`` characters of *output* once redacted, read with bounded
    memory."""
    output.seek(0, os.SEEK_END)
    size = output.tell()
    start = max(0, size - _OUTPUT_TAIL_BYTES)
    output.seek(start)
    raw = output.read(_OUTPUT_TAIL_BYTES)
    if start > 0:
        # Drop leading UTF-8 continuation bytes so a mid-character seek does not add U+FFFD.
        offset = 0
        while offset < len(raw) and (raw[offset] & 0xC0) == 0x80:
            offset += 1
        raw = raw[offset:]
    return redact(raw.decode(errors="replace").strip())[-_OUTPUT_TAIL:]


async def _run_command(
    command: str,
    workspace: Path,
    env: Mapping[str, str],
    deadline: float | None,
    timeout_seconds: int | None,
    redact: Callable[[str], str],
) -> StepResult | None:
    """Run one command to its end, and return its step result unless it exits with 0."""
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return StepResult(ending=StepEnding.FAILED, summary=f'"{command}" could not start: {exc}')
    if not argv:
        return StepResult(
            ending=StepEnding.FAILED, summary=f'"{command}" could not start: empty command'
        )
    # A file rather than a pipe: a background child can hold a pipe open after the command exits,
    # and what a timed-out command wrote survives the kill.
    with TemporaryFile() as output:
        outcome = await run_subprocess(
            argv,
            cwd=workspace,
            env=env,
            deadline=deadline,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT,
        )
        match outcome:
            case ProcessStartError(message=message):
                return StepResult(
                    ending=StepEnding.FAILED, summary=f'"{command}" could not start: {message}'
                )
            case ProcessExited(returncode=0):
                return None
            case ProcessTimedOut():
                tail = _read_tail(output, redact)
                return StepResult(
                    ending=StepEnding.TIMED_OUT,
                    summary=(
                        f"The commands ran past the step's timeout of {timeout_seconds}s.\n{tail}"
                    ).strip(),
                )
            case ProcessExited(returncode=code):
                tail = _read_tail(output, redact)
                return StepResult(
                    ending=StepEnding.FAILED,
                    summary=f'"{command}" exited with code {code}.\n{tail}'.strip(),
                )
