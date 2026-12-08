"""What a workbench's steps share: running commands, calling a tool, what a check records, and
the bound on a step's result."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO
from uuid import uuid4

from pydantic import JsonValue

from kinby.contracts import (
    CodeStepRun,
    Event,
    MessageDelta,
    StepEnding,
    StepResult,
    StepRunCommand,
    ToolCall,
)
from kinby.plugins.errors import exception_message
from kinby.plugins.hooks import Hook, HookResult, StepEnd
from kinby.plugins.tools import Tool

#: Names one subprocess launch of a step in the environment of every process it starts.
LAUNCH_ENV = "KINBY_LAUNCH"
#: How much of a failed or timed-out command's output its step's summary keeps, from the end.
_OUTPUT_TAIL = 2_000
#: How many bytes from the end of a command's output file are read to build its tail.
_OUTPUT_TAIL_BYTES = 64 * 1024
#: The longest summary a step result keeps.
_SUMMARY_CHARACTERS = 16_000
#: The largest step result a workbench sends, serialized. Far under the hub's frame limit.
_RESULT_BYTES = 1024 * 1024


def kill_leftovers(launch: str) -> None:
    """Kill every process *launch* started that is still running.

    A command or coding client can start children in process groups of their own, and a server it
    starts can outlive it, so killing its group misses both. Each still carries the launch in its
    environment. Only Linux has /proc to find them in.
    """
    marker = f"{LAUNCH_ENV}={launch}".encode()
    for environ in Path("/proc").glob("[0-9]*/environ"):
        with suppress(OSError):
            if marker not in environ.read_bytes().split(b"\0"):
                continue
            pidfd = os.pidfd_open(int(environ.parent.name))
            try:
                # Re-check after pinning the pidfd so a recycled PID is never signalled.
                if marker in environ.read_bytes().split(b"\0"):
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            finally:
                os.close(pidfd)


async def stop_process_tree(process: asyncio.subprocess.Process | None, launch: str) -> None:
    """Kill *process*'s group if it is still running, reap it, then kill any escaped leftovers.

    Only signals the numeric process group while *process* has not been reaped yet, so a recycled
    process group ID is never signalled.
    """
    try:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
    finally:
        kill_leftovers(launch)


def last_message(events: Sequence[Event]) -> str:
    """What the agent said after its last tool call."""
    text = ""
    for event in events:
        match event.payload:
            case MessageDelta(text=delta):
                text += delta
            case ToolCall():
                text = ""
    return text.strip()


async def run_commands(
    commands: Sequence[str], timeout_seconds: int | None, workspace: Path
) -> StepResult:
    """Run each command in *workspace* without a shell. The first that exits non-zero fails.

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
        ended = await _run_command(command, workspace, deadline, timeout_seconds)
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
    ended clean and keeps any other ending.
    """
    end = StepEnd(
        workspace=folder,
        ending=result.ending,
        work_item=command.work_item,
        results=command.results,
    )
    try:
        record = await found.record(end)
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


def _read_tail(output: IO[bytes]) -> str:
    """The last ``_OUTPUT_TAIL`` characters of *output*, read with bounded memory."""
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
    return raw.decode(errors="replace").strip()[-_OUTPUT_TAIL:]


async def _run_command(
    command: str, workspace: Path, deadline: float | None, timeout_seconds: int | None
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
    launch = uuid4().hex
    # A file rather than a pipe: a background child can hold a pipe open after the command exits,
    # and what a timed-out command wrote survives the kill.
    with TemporaryFile() as output:
        process: asyncio.subprocess.Process | None = None
        started = False
        timed_out = False
        try:
            async with asyncio.timeout_at(deadline):
                started = True
                try:
                    process = await asyncio.create_subprocess_exec(
                        *argv,
                        cwd=workspace,
                        env=os.environ | {LAUNCH_ENV: launch},
                        stdout=output,
                        stderr=asyncio.subprocess.STDOUT,
                        # Its own process group, so whatever the command starts is killed with it.
                        start_new_session=True,
                    )
                except (OSError, ValueError) as exc:
                    started = False
                    return StepResult(
                        ending=StepEnding.FAILED, summary=f'"{command}" could not start: {exc}'
                    )
                await process.wait()
                # When launch crosses the deadline and the child has already exited, wait()
                # returns without yielding and the timeout callback never fires.
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    timed_out = True
        except TimeoutError:
            timed_out = True
        finally:
            if started:
                await stop_process_tree(process, launch)
        if not timed_out and process is not None and process.returncode == 0:
            return None
        tail = _read_tail(output)
    if timed_out:
        return StepResult(
            ending=StepEnding.TIMED_OUT,
            summary=(
                f"The commands ran past the step's timeout of {timeout_seconds}s.\n{tail}".strip()
            ),
        )
    assert process is not None
    return StepResult(
        ending=StepEnding.FAILED,
        summary=f'"{command}" exited with code {process.returncode}.\n{tail}'.strip(),
    )
