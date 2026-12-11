"""Default workspace shell tool."""

import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from selectors import EVENT_READ, BaseSelector, DefaultSelector
from time import monotonic

from kinby.instance.code import child_environment
from kinby.plugins import ToolContext, tool

OUTPUT_CAP = 30_000
#: How far past the cap a stream is read, so a secret the cap cuts through is redacted whole.
_REDACTION_MARGIN = 4_096
_DRAIN_SECONDS = 2
_POLL_SECONDS = 0.1


@tool(write=True)
def bash(command: str, context: ToolContext) -> str:
    """Run a Bash command in the workspace."""
    _, output = run_capped(
        ("bash", "-c", command),
        cwd=context.workspace,
        timeout_seconds=context.instance.manifest.tools.bash_timeout_seconds,
        label="Bash",
        redact=context.redact,
        env=child_environment(context.instance.manifest.tools.bash_secrets),
    )
    return output


@dataclass
class _Stream:
    """Bytes kept from one subprocess stream, and whether more arrived past its cap."""

    data: bytearray = field(default_factory=bytearray)
    truncated: bool = False


def run_capped(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    label: str,
    redact: Callable[[str], str],
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run *argv* and return its exit code and its output, led by a nonzero exit code, capped
    once *redact* has redacted it.

    A run past *timeout_seconds* is killed and raises TimeoutError, which names *label*.
    """
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stdout_pipe = process.stdout
    stderr_pipe = process.stderr
    if stdout_pipe is None or stderr_pipe is None:
        raise RuntimeError(f"{label} pipes were not opened.")
    stdout = _Stream()
    stderr = _Stream()
    with stdout_pipe, stderr_pipe, DefaultSelector() as selector:
        selector.register(stdout_pipe, EVENT_READ, stdout)
        selector.register(stderr_pipe, EVENT_READ, stderr)
        exited = _read_until(selector, timeout_seconds, lambda: process.poll() is not None)
        if not exited:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        # A background child can hold the pipes open; once they close, its next write fails.
        _read_until(selector, _DRAIN_SECONDS, lambda: not selector.get_map())
    if not exited:
        output = _capped(_render_output(stdout, stderr, redact))
        detail = f"\n{output}" if output else ""
        raise TimeoutError(f"{label} timed out after {timeout_seconds} seconds.{detail}")
    output = _render_output(stdout, stderr, redact)
    if process.returncode:
        output = f"Exit code: {process.returncode}\n{output}"
    return process.returncode, _capped(output)


def _read_until(selector: BaseSelector, seconds: float, done: Callable[[], bool]) -> bool:
    deadline = monotonic() + seconds
    while not done():
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        for key, _ in selector.select(min(remaining, _POLL_SECONDS)):
            if chunk := os.read(key.fd, 8_192):
                stream: _Stream = key.data
                room = OUTPUT_CAP + _REDACTION_MARGIN - len(stream.data)
                if room > 0:
                    stream.data.extend(chunk[:room])
                if len(chunk) > room:
                    stream.truncated = True
            else:
                selector.unregister(key.fileobj)
    return True


def _render_output(stdout: _Stream, stderr: _Stream, redact: Callable[[str], str]) -> str:
    sections: list[str] = []
    if stdout.data and (out := _redact_stream(stdout, redact)):
        sections.append(out)
    if stderr.data and (err := _redact_stream(stderr, redact)):
        sections.append(f"stderr:\n{err}")
    return "\n".join(sections)


def _redact_stream(stream: _Stream, redact: Callable[[str], str]) -> str:
    raw = stream.data
    if not stream.truncated or len(raw) <= OUTPUT_CAP:
        return redact(raw.decode(errors="replace"))
    cut = _utf8_boundary(raw, OUTPUT_CAP)
    full = redact(raw.decode(errors="replace"))
    keep = redact(raw[:cut].decode(errors="replace"))
    if full.startswith(keep):
        return keep
    # A secret straddled *cut*: stop where the full redaction diverges from the safe prefix.
    diff = next(
        (i for i, (a, b) in enumerate(zip(keep, full, strict=False)) if a != b),
        min(len(keep), len(full)),
    )
    return full[:diff]


def _utf8_boundary(data: bytes | bytearray, limit: int) -> int:
    """Largest index <= *limit* that does not split a UTF-8 code point."""
    cut = limit
    floor = max(0, limit - 3)
    while cut > floor and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return cut


def _capped(text: str) -> str:
    return text[:OUTPUT_CAP]
