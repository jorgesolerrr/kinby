"""Run a coding client in the workspace, and read what its event stream says about the run.

The stream only ever describes the run. Whether the step did its work is its hook's to record.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryFile
from typing import IO

from kinby.contracts import (
    CodingClient,
    CodingModel,
    CodingSessionId,
    DelegatedRun,
    DelegatedRunOutcome,
    FactoryRunOrigin,
    ReasoningEffort,
    StepEnding,
    TokenTotals,
    UsageSource,
)
from kinby.core.redaction import scrub_json_line
from kinby.core.session_recalls import session_environment
from kinby.core.steps import (
    ProcessExited,
    ProcessStartError,
    ProcessTimedOut,
    run_subprocess,
)
from kinby.instance.code import child_environment
from kinby.instance.layout import AGY_DIR, CLAUDE_DIR

_AGY_TOKEN_VARIABLE = "ANTIGRAVITY_OAUTH_TOKEN"
#: Where agy keeps its conversations and token, and its config, under the home's ``.gemini``.
_AGY_DIRS = ("antigravity-cli", "config")
_AGY_TOKEN = Path("antigravity-cli") / "antigravity-oauth-token"
#: Held shared by each agy run while it runs, and exclusive to point the links elsewhere.
_AGY_LOCK = "kinby-agy.lock"
_CLAUDE_TOKEN_VARIABLE = "CLAUDE_CODE_OAUTH_TOKEN"
#: What no client gets, even from a factory that requires it: the keys that would bill an API
#: over its subscription login, and the clients' subscription tokens, which only Claude gets, its
#: own. agy finds its token in its file instead.
_WITHHELD = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "GEMINI_API_KEY",
        _CLAUDE_TOKEN_VARIABLE,
        _AGY_TOKEN_VARIABLE,
    }
)
#: How much of a failed client's error output the summary keeps, from the end.
_ERROR_TAIL = 2_000
#: Claude's names for its token counts, in the order claude_tokens reads them.
_STREAMED_USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_RESULT_USAGE = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
#: Codex names a limit's reset in local time: "try again at 3:05 PM." or
#: "at Sep 26th, 2026 3:05 PM."
_CODEX_RETRY = re.compile(r"try again at ([^.]+)\.")
_ORDINAL_DAY = re.compile(r"(\d+)(?:st|nd|rd|th),")
#: An agy error that a plan limit refused the run, and the ISO 8601 time it resets at.
_AGY_LIMIT = re.compile(r"quota|rate.?limit|usage limit|RESOURCE_EXHAUSTED", re.IGNORECASE)
_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})")
#: How long a coding client runs when nothing names its timeout.
CLIENT_TIMEOUT_SECONDS = 60 * 60


@dataclass(frozen=True)
class CodingRun:
    """One run of a coding client, however it ended."""

    ending: StepEnding
    #: What the client said last, then why the run did not end clean and whether the session it
    #: resumed was lost.
    summary: str
    #: The session the run went on in. None when the stream does not name it, or when Claude's
    #: was cut off before its result.
    session: CodingSessionId | None
    #: The run as the client reports it, None when it never started. A run in a session counts
    #: the session's running total.
    reported: DelegatedRun | None
    #: The session whose transcript holds the run, named from the stream's start, so a run cut
    #: off before its end has one too.
    transcript: CodingSessionId | None


async def run_coding_client(
    client: CodingClient,
    prompt: str,
    workspace: Path,
    *,
    instance: Path | None,
    state_dir: Path,
    resume: CodingSessionId | None,
    timeout_seconds: int,
    model: CodingModel | None,
    effort: ReasoningEffort | None,
    origin: FactoryRunOrigin | None = None,
    attempt: int | None = None,
    transcript: Path | None = None,
    redact: Callable[[str], str],
    secrets: Collection[str] = (),
) -> CodingRun:
    """Run *client* in *workspace* with *prompt* on its input, continuing *resume* if given.
    Of the variables named like secrets, it gets *secrets*, but for an API key, and its own
    subscription token.

    A `kinby` command the client runs finds *instance*, wherever the workspace is, and knows the
    step of the run *origin* names and the *attempt* at it, when a step runs the client. The
    client's event stream is redacted with *redact* before it is written to *transcript*, when
    given, and the returned summary and failed error tail are redacted with *redact* as well.

    Claude and agy keep their sessions in *state_dir*, which outlives the container. When Claude no
    longer has *resume*, the prompt runs once more in a new session, and that run is the one
    returned. Both runs share the one timeout. Claude runs every command in the foreground, and
    may wait for one as long as the timeout. A *model* or *effort* of None leaves the client's
    default.
    """
    run = partial(
        _run,
        client,
        prompt,
        workspace,
        instance=instance,
        state_dir=state_dir,
        origin=origin,
        attempt=attempt,
        timeout_seconds=timeout_seconds,
        deadline=asyncio.get_running_loop().time() + timeout_seconds,
        model=model,
        effort=effort,
        transcript=transcript,
        redact=redact,
        secrets=secrets,
    )
    ran, errors = await run(resume)
    if (
        client is CodingClient.CLAUDE
        and resume is not None
        and ran.ending is StepEnding.FAILED
        and f"No conversation found with session ID: {resume}" in errors
    ):
        again, _ = await run(None)
        return _ended(
            again, again.ending, f"Session {resume} was lost, so {client} ran in a new one."
        )
    return ran


async def _run(
    client: CodingClient,
    prompt: str,
    workspace: Path,
    resume: CodingSessionId | None,
    *,
    instance: Path | None,
    state_dir: Path,
    origin: FactoryRunOrigin | None,
    attempt: int | None,
    timeout_seconds: int,
    deadline: float,
    model: CodingModel | None,
    effort: ReasoningEffort | None,
    transcript: Path | None,
    redact: Callable[[str], str],
    secrets: Collection[str],
) -> tuple[CodingRun, str]:
    """One run of *client*, killed at the event loop's *deadline*, and its error output."""
    held = ExitStack()
    if client is CodingClient.AGY:
        try:
            held.enter_context(_keep_agy_state(state_dir))
        except OSError as exc:
            summary = redact(f"agy could not start: {exc}")
            return CodingRun(StepEnding.FAILED, summary, None, None, None), ""
    # Pipe stdout through a line redactor so secrets never reach *transcript* on disk, while
    # run_subprocess tears down the process tree on exit, timeout, or cancellation so the write
    # end always closes and the reader drains what the client wrote before stopping.
    with held, TemporaryFile() as stdin, TemporaryFile() as stderr:
        stdin.write(_input(client, prompt).encode())
        stdin.seek(0)
        reader, writer = _pipe()
        drain = asyncio.create_task(asyncio.to_thread(_stream_output, reader, transcript, redact))
        try:
            try:
                outcome = await run_subprocess(
                    _command(client, workspace, resume, model, effort),
                    cwd=workspace,
                    env=_environment(client, instance, state_dir, timeout_seconds, secrets)
                    | ({} if origin is None else session_environment(origin, attempt)),
                    deadline=deadline,
                    stdin=stdin,
                    stdout=writer,
                    stderr=stderr,
                )
            finally:
                writer.close()
            output = await drain
        except BaseException:
            with suppress(Exception):
                await asyncio.shield(drain)
            raise
        if isinstance(outcome, ProcessStartError):
            ran = CodingRun(
                StepEnding.FAILED,
                redact(f"{client} could not start: {outcome.message}"),
                None,
                None,
                None,
            )
            return ran, ""
        stderr.seek(0)
        errors = stderr.read().decode(errors="replace")
    events = _json_events(output)
    parse = {CodingClient.CLAUDE: _claude, CodingClient.CODEX: _codex, CodingClient.AGY: _agy}
    said, reported = parse[client](events, outcome.duration_ms)
    ran = CodingRun(
        StepEnding.CLEAN,
        redact(said),
        reported.session,
        reported,
        reported.session or _started(events),
    )
    match outcome:
        case ProcessTimedOut():
            reason = f"{client} ran past its {timeout_seconds}-second timeout and was killed."
            return _ended(ran, StepEnding.TIMED_OUT, reason), errors
        case ProcessExited(returncode=0):
            return ran, errors
        case ProcessExited(returncode=code) if code < 0:
            reason = f"{client} was killed by signal {-code}."
            return _ended(ran, StepEnding.FAILED, reason), errors
        case ProcessExited(returncode=code):
            tail = redact(errors.strip())[-_ERROR_TAIL:]
            reason = f"{client} exited with code {code}.\n{tail}".strip()
            return _ended(ran, StepEnding.FAILED, reason), errors


def _pipe() -> tuple[IO[bytes], IO[bytes]]:
    read_fd, write_fd = os.pipe()
    try:
        reader = os.fdopen(read_fd, "rb")
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    try:
        writer = os.fdopen(write_fd, "wb", buffering=0)
    except BaseException:
        reader.close()
        os.close(write_fd)
        raise
    return reader, writer


def _stream_output(reader: IO[bytes], transcript: Path | None, redact: Callable[[str], str]) -> str:
    """Read stdout lines from *reader*, redact each before appending to *transcript*, and return
    the redacted stream."""
    chunks: list[str] = []
    with (
        reader,
        transcript.open("w", encoding="utf-8") if transcript is not None else nullcontext() as file,
    ):
        for raw_line in reader:
            redacted = scrub_json_line(raw_line.decode(errors="replace"), redact)
            chunks.append(redacted)
            if file is not None:
                file.write(redacted)
                file.flush()
    return "".join(chunks)


def signed_in_clients(state_dir: Path) -> tuple[CodingClient, ...]:
    """The coding clients installed here whose subscription login holds credentials.

    Claude and agy sign in with their token, or keep their credentials where *state_dir* has
    them keep their sessions. Codex keeps them in its home.
    """
    files = credential_files(state_dir)
    credentials = {
        CodingClient.CLAUDE: _CLAUDE_TOKEN_VARIABLE in os.environ
        or files[CodingClient.CLAUDE].is_file(),
        CodingClient.CODEX: files[CodingClient.CODEX].is_file(),
        CodingClient.AGY: bool(os.environ.get(_AGY_TOKEN_VARIABLE))
        or files[CodingClient.AGY].is_file(),
    }
    return tuple(client for client in CodingClient if credentials[client] and shutil.which(client))


def credential_files(state_dir: Path) -> dict[CodingClient, Path]:
    """Where each coding client keeps the credentials of its subscription login, whether or not
    it signed in: Claude and agy where *state_dir* has them keep their sessions, Codex in its
    home."""
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return {
        CodingClient.CLAUDE: state_dir / CLAUDE_DIR / ".credentials.json",
        CodingClient.CODEX: codex_home / "auth.json",
        CodingClient.AGY: state_dir / AGY_DIR / _AGY_TOKEN,
    }


def own_tokens(run: DelegatedRun, earlier: Iterable[DelegatedRun]) -> DelegatedRun:
    """*run* with only its own tokens: what the earlier runs of its session counted comes off.

    A client counts a session's running total, so a run that continues a session reports less
    than the client read.
    """
    if run.session is None:
        return run
    before = [other for other in earlier if other.session == run.session]
    return run.model_copy(
        update={
            name: max(getattr(run, name) - sum(getattr(other, name) for other in before), 0)
            for name in TokenTotals.model_fields
        }
    )


def _command(
    client: CodingClient,
    workspace: Path,
    resume: CodingSessionId | None,
    model: CodingModel | None,
    effort: ReasoningEffort | None,
) -> tuple[str, ...]:
    """The client's non-interactive command line. The prompt goes on its input."""
    match client:
        case CodingClient.CLAUDE:
            command = (
                "claude",
                "-p",
                "--permission-mode",
                "acceptEdits",
                "--permission-prompts",
                "none",
                "--allowedTools",
                "Read,Write,Edit,Bash,Glob,Grep,Skill",
                "--output-format",
                "stream-json",
                "--verbose",
                *(() if model is None else ("--model", model)),
                *(() if effort is None else ("--effort", effort)),
            )
            return command if resume is None else (*command, "--resume", resume)
        case CodingClient.CODEX:
            options = (
                "--json",
                "--dangerously-bypass-approvals-and-sandbox",
                *(() if model is None else ("--model", model)),
                *(() if effort is None else ("--config", f"model_reasoning_effort={effort}")),
            )
            if resume is None:
                return ("codex", "exec", *options, "--cd", str(workspace), "-")
            return ("codex", "exec", "resume", *options, resume, "-")
        case CodingClient.AGY:
            return (
                "agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--dangerously-skip-permissions",
                *(() if model is None else ("--model", model)),
                *(() if effort is None else ("--effort", effort)),
                *(() if resume is None else ("--conversation", resume)),
            )


def _input(client: CodingClient, prompt: str) -> str:
    """What *client* reads on its input: the prompt, or for agy one message holding it, which
    agy answers in one turn before it exits at the input's end."""
    if client is CodingClient.AGY:
        return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
    return prompt


@contextmanager
def _keep_agy_state(state_dir: Path) -> Iterator[None]:
    """Keep agy's config, conversations and token in *state_dir*, which outlives the container,
    with the token the instance holds, if any, while agy runs. An empty token is none.

    Only the home moves where agy keeps them, and the commands agy runs share its home. So those
    places in the home link to *state_dir* instead. Instances that share a home share the links:
    a run holds a shared lock on them until agy exits, and points them at its own *state_dir*
    only while no other run holds it, failing when another instance's agy is running.
    """
    kept = (state_dir / AGY_DIR).absolute()
    gemini = Path.home() / ".gemini"
    for name in _AGY_DIRS:
        (kept / name).mkdir(parents=True, exist_ok=True)
    gemini.mkdir(parents=True, exist_ok=True)
    fd = os.open(gemini / _AGY_LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        while not all(_links_to(gemini / name, kept / name) for name in _AGY_DIRS):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OSError("agy is running for another instance that shares this home") from None
            for name in _AGY_DIRS:
                link = gemini / name
                link.unlink(missing_ok=True)
                link.symlink_to(kept / name, target_is_directory=True)
            # Not atomic, so the loop checks the links again under the shared lock.
            fcntl.flock(fd, fcntl.LOCK_SH)
        if token := os.environ.get(_AGY_TOKEN_VARIABLE):
            path = kept / _AGY_TOKEN
            path.touch(mode=0o600)
            path.chmod(0o600)
            path.write_text(token)
        yield
    finally:
        os.close(fd)


def _links_to(link: Path, target: Path) -> bool:
    return link.is_symlink() and link.readlink() == target


def _environment(
    client: CodingClient,
    instance: Path | None,
    state_dir: Path,
    timeout_seconds: int,
    secrets: Collection[str],
) -> dict[str, str]:
    """A client runs on its subscription login, never on an API key the instance holds. Of the
    variables named like secrets, it gets *secrets* and its own token alone."""
    own = {_CLAUDE_TOKEN_VARIABLE} if client is CodingClient.CLAUDE else set()
    environment = child_environment({*secrets} - _WITHHELD | own)
    if instance is not None:
        environment["KINBY_INSTANCE"] = str(instance)
    if client is CodingClient.CLAUDE:
        environment["CLAUDE_CONFIG_DIR"] = str(state_dir / CLAUDE_DIR)
        # `claude -p` exits when its turn ends, with whatever it left in the background still
        # running. So a suite longer than Claude's 10 minutes for one command ended the step
        # with the work uncommitted. Claude runs every command in the foreground instead, for
        # as long as the step may take, even one that names no timeout of its own.
        environment["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        environment["BASH_MAX_TIMEOUT_MS"] = str(timeout_seconds * 1000)
        environment["BASH_DEFAULT_TIMEOUT_MS"] = str(timeout_seconds * 1000)
    return environment


def _ended(ran: CodingRun, ending: StepEnding, reason: str) -> CodingRun:
    """*ran* ending as *ending*, with *reason* after what the client said."""
    summary = f"{ran.summary}\n{reason}" if ran.summary else reason
    return CodingRun(ending, summary, ran.session, ran.reported, ran.transcript)


def _claude(events: list[dict[str, object]], duration_ms: int) -> tuple[str, DelegatedRun]:
    """What Claude said last, and its run as its stream reports it, whatever state it is in.

    Tokens come from the result's ``modelUsage``, which covers subagents. A stream cut off before
    its result counts the messages it carried, which are no session's running total, so that run
    names no session.
    """
    result = next((event for event in reversed(events) if event.get("type") == "result"), None)
    if result is None:
        messages = {
            message_id: message
            for event in events
            if event.get("type") == "assistant"
            and isinstance(message := event.get("message"), dict)
            and isinstance(message_id := message.get("id"), str)
        }
        counted = [
            (model, claude_tokens(usage))
            for message in messages.values()
            if isinstance(model := message.get("model"), str)
            and isinstance(usage := message.get("usage"), dict)
        ]
        said, session, turns, succeeded = "", None, len(messages), False
    else:
        by_model = result.get("modelUsage")
        counted = [
            (model, claude_tokens(usage, _RESULT_USAGE))
            for model, usage in (by_model.items() if isinstance(by_model, dict) else ())
            if isinstance(usage, dict)
        ]
        said = result.get("result")
        said = said.strip() if isinstance(said, str) else ""
        session = result.get("session_id")
        session = CodingSessionId(session) if isinstance(session, str) and session else None
        turns = _count(result.get("num_turns"))
        succeeded = result.get("is_error") is False and result.get("subtype") == "success"
    resets_at = next(
        (
            datetime.fromtimestamp(reset, UTC)
            for event in events
            if event.get("type") == "rate_limit_event"
            and isinstance(info := event.get("rate_limit_info"), dict)
            and info.get("status") == "rejected"
            and type(reset := info.get("resetsAt")) is int
        ),
        None,
    )
    return said, _reported(
        UsageSource.CLAUDE_SUBSCRIPTION,
        "claude-code",
        [model for model, tokens in counted if tokens.total],
        [tokens for _, tokens in counted],
        duration_ms=duration_ms,
        client_turns=turns,
        succeeded=succeeded,
        resets_at=resets_at,
        session=session,
    )


def _started(events: list[dict[str, object]]) -> CodingSessionId | None:
    """The session Claude's init event names, which a stream cut off before its result holds."""
    return next(
        (
            CodingSessionId(session)
            for event in events
            if event.get("type") == "system"
            and event.get("subtype") == "init"
            and isinstance(session := event.get("session_id"), str)
            and session
        ),
        None,
    )


def claude_tokens(
    usage: dict[object, object], names: tuple[str, str, str, str] = _STREAMED_USAGE
) -> TokenTotals:
    """One model's counts as Claude names them: uncached input, output, cache read and created.

    kinby's input counts cached input too.
    """
    uncached, output, read, created = (_count(usage.get(name)) for name in names)
    return TokenTotals(
        input_tokens=uncached + read + created,
        output_tokens=output,
        cache_read_tokens=read,
        cache_creation_tokens=created,
    )


def _codex(events: list[dict[str, object]], duration_ms: int) -> tuple[str, DelegatedRun]:
    """What Codex said last, and its run as its stream reports it, whatever state it is in.

    ``turn.completed`` counts the thread's running total, its input counting cached input too.
    The stream never names the model.
    """
    session = next(
        (
            CodingSessionId(thread)
            for event in events
            if event.get("type") == "thread.started"
            and isinstance(thread := event.get("thread_id"), str)
            and thread
        ),
        None,
    )
    messages = [
        text.strip()
        for event in events
        if event.get("type") == "item.completed"
        and isinstance(item := event.get("item"), dict)
        and item.get("type") == "agent_message"
        and isinstance(text := item.get("text"), str)
    ]
    completed = [event for event in events if event.get("type") == "turn.completed"]
    failures = [
        message
        for event in events
        if event.get("type") in {"turn.failed", "error"}
        and isinstance(
            message := (
                error.get("message")
                if isinstance(error := event.get("error"), dict)
                else event.get("message")
            ),
            str,
        )
    ]
    usage = completed[-1].get("usage") if completed else None
    counted = (
        [
            TokenTotals(
                input_tokens=_count(usage.get("input_tokens")),
                output_tokens=_count(usage.get("output_tokens")),
                cache_read_tokens=_count(usage.get("cached_input_tokens")),
                cache_creation_tokens=_count(usage.get("cache_write_input_tokens")),
            )
        ]
        if isinstance(usage, dict)
        else []
    )
    limited = (_codex_reset(message) for message in failures if "usage limit" in message.lower())
    return messages[-1] if messages else "", _reported(
        UsageSource.CHATGPT_SUBSCRIPTION,
        "codex",
        [],
        counted,
        duration_ms=duration_ms,
        client_turns=sum(
            event.get("type") in {"turn.completed", "turn.failed"} for event in events
        ),
        succeeded=bool(completed) and not failures,
        resets_at=next((reset for reset in limited if reset is not None), None),
        session=session,
    )


def _codex_reset(message: str) -> datetime | None:
    """The reset time a Codex usage-limit message names, read in this machine's time zone."""
    match = _CODEX_RETRY.search(message)
    if match is None:
        return None
    stamp = _ORDINAL_DAY.sub(r"\1,", match.group(1).strip())
    with suppress(ValueError):
        return datetime.strptime(stamp, "%b %d, %Y %I:%M %p").astimezone()
    try:
        at = datetime.strptime(stamp, "%I:%M %p").time()
    except ValueError:
        return None
    return datetime.combine(date.today(), at).astimezone()


def _agy(events: list[dict[str, object]], duration_ms: int) -> tuple[str, DelegatedRun]:
    """What agy said, and its run as its stream reports it, whatever state it is in.

    The result counts the conversation's running total, its input leaving out what it read from
    cache and its output counting its thinking. A stream cut off before its result counts
    nothing, and says what its answer's text deltas carried.
    """
    init = next((event for event in events if event.get("event") == "init"), {})
    found = next((event.get("result") for event in events if event.get("event") == "result"), None)
    result = found if isinstance(found, dict) else {}
    session = next(
        (
            CodingSessionId(conversation)
            for conversation in (result.get("conversation_id"), init.get("conversation_id"))
            if isinstance(conversation, str) and conversation
        ),
        None,
    )
    answers: dict[object, str] = {}
    for event in events:
        update = event.get("step_update")
        if (
            isinstance(update, dict)
            and update.get("step_type") == "agent_response"
            and isinstance(delta := update.get("text_delta"), str)
        ):
            step = update.get("step_index")
            answers[step] = answers.get(step, "") + delta
    response = result.get("response")
    said = (
        response.strip()
        if isinstance(response, str) and response.strip()
        else "\n".join(text.strip() for text in answers.values() if text.strip())
    )
    usage = result.get("usage")
    counted = (
        [
            TokenTotals(
                input_tokens=_count(usage.get("input_tokens"))
                + _count(usage.get("cache_read_tokens")),
                output_tokens=_count(usage.get("output_tokens")),
                cache_read_tokens=_count(usage.get("cache_read_tokens")),
            )
        ]
        if isinstance(usage, dict)
        else []
    )
    settings = init.get("init")
    model = settings.get("model") if isinstance(settings, dict) else None
    return said, _reported(
        UsageSource.ANTIGRAVITY_SUBSCRIPTION,
        "agy",
        [model] if isinstance(model, str) else [],
        counted,
        duration_ms=duration_ms,
        client_turns=_count(result.get("num_turns")),
        succeeded=result.get("status") == "SUCCESS",
        resets_at=_agy_reset(result.get("error")),
        session=session,
    )


def _agy_reset(error: object) -> datetime | None:
    """The reset time an agy quota or rate-limit error names, when it names one."""
    if not isinstance(error, str) or not _AGY_LIMIT.search(error):
        return None
    match = _ISO_TIME.search(error)
    with suppress(ValueError):
        return None if match is None else datetime.fromisoformat(match.group())
    return None


def _reported(
    source: UsageSource,
    client: str,
    models: list[str],
    counted: list[TokenTotals],
    *,
    duration_ms: int,
    client_turns: int,
    succeeded: bool,
    resets_at: datetime | None,
    session: CodingSessionId | None,
) -> DelegatedRun:
    """The delegated run that *counted* the tokens. One the plan refused is limited.

    A limit without a reset time counts as a failure: kinby has to say when the window resets.
    """
    if succeeded:
        outcome = DelegatedRunOutcome.COMPLETED
    elif resets_at is not None:
        outcome = DelegatedRunOutcome.LIMITED
    else:
        outcome = DelegatedRunOutcome.FAILED
    return DelegatedRun(
        usage_source=source,
        client=client,
        models=sorted(set(models)),
        input_tokens=sum(tokens.input_tokens for tokens in counted),
        output_tokens=sum(tokens.output_tokens for tokens in counted),
        cache_read_tokens=sum(tokens.cache_read_tokens for tokens in counted),
        cache_creation_tokens=sum(tokens.cache_creation_tokens for tokens in counted),
        duration_ms=duration_ms,
        client_turns=client_turns,
        outcome=outcome,
        resets_at=resets_at if outcome is DelegatedRunOutcome.LIMITED else None,
        session=session,
    )


def _count(value: object) -> int:
    return value if type(value) is int and value >= 0 else 0


def _json_events(source: str) -> list[dict[str, object]]:
    """Every JSON object line in a client's event stream, skipping anything else."""
    events: list[dict[str, object]] = []
    for line in source.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events
