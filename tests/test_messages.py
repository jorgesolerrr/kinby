"""The runtime's readers of what the assistant said, over the historical deltas and the
completed messages of ADR 0141, and over both in one thread."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from kinby.contracts import (
    ErrorCode,
    Event,
    MemoryConsolidated,
    MessageCompleted,
    MessageDelta,
    MessageStatus,
    ModelCompleted,
    Payload,
    RoutineName,
    RoutineOrigin,
    RoutineTrigger,
    ToolCall,
    ToolResult,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnStarted,
)
from kinby.core.events import EventLog
from kinby.core.routine_history import routine_history
from kinby.core.steps import last_message
from kinby.memory import GraphStore, RecapDraft, RecapWriter
from kinby.memory.reflection import reflection_step
from tests.test_consolidation import fact
from tests.test_recap import ScriptedRecapModel
from tests.test_recap import _instance as recap_instance
from tests.test_routines import instance_at

_ROUTINE = RoutineOrigin(name=RoutineName("news"), trigger=RoutineTrigger.SCHEDULED)
_REFLECTION = RoutineOrigin(
    name=RoutineName("reflection"), trigger=RoutineTrigger.SCHEDULED, dreaming_stage=True
)
_DONE = ModelCompleted(model="openai:main", duration_ms=5, input_tokens=3, output_tokens=2)
_FIRST = "Let me look first."
_ANSWER = "Fixed it.\nAll tests pass."
_PARTIAL = "Fixing the"


def _said(
    text: str, *, historical: bool, status: MessageStatus = MessageStatus.COMPLETED
) -> list[Payload]:
    """One assistant message as the writer recorded it: in streamed chunks before ADR 0141, or
    once when it ended."""
    if historical:
        half = len(text) // 2
        return [MessageDelta(text=text[:half]), MessageDelta(text=text[half:])]
    return [MessageCompleted(message_id=uuid4(), text=text, status=status)]


def _tool(call_id: str) -> list[Payload]:
    return [
        ToolCall(call_id=call_id, name="read", arguments={"path": call_id}),
        ToolResult(call_id=call_id, name="read", output="body", error=False),
    ]


def _started(origin: RoutineOrigin | None = None) -> TurnStarted:
    if origin is None:
        return TurnStarted(message="Fix the bug", model="openai:main")
    return TurnStarted(message="Fix the bug", model="openai:main", origin=origin)


def _worked(first: bool, answer: bool, origin: RoutineOrigin | None = None) -> list[Payload]:
    """A turn that says something, calls a tool, makes a model call with no text that calls
    another, and answers. *first* and *answer* say whether each message is historical."""
    return [
        _started(origin),
        *_said(_FIRST, historical=first),
        _DONE,
        *_tool("read-1"),
        _DONE,
        *_tool("read-2"),
        *_said(_ANSWER, historical=answer),
        _DONE,
        TurnCompleted(input_tokens=9, output_tokens=6),
    ]


def _cut_short(
    historical: bool, closing: TurnInterrupted | TurnFailed, origin: RoutineOrigin | None = None
) -> list[Payload]:
    """A turn interrupted or failed while the model was answering after a tool call."""
    status = (
        MessageStatus.INTERRUPTED if isinstance(closing, TurnInterrupted) else MessageStatus.FAILED
    )
    return [
        _started(origin),
        *_said(_FIRST, historical=historical),
        _DONE,
        *_tool("read-1"),
        *_said(_PARTIAL, historical=historical, status=status),
        closing,
    ]


_WORKED = pytest.mark.parametrize(
    "first,answer", [(True, True), (False, False), (True, False)], ids=["old", "new", "mixed"]
)
_INTERRUPTED = TurnInterrupted()
_FAILED = TurnFailed(code=ErrorCode.INTERNAL, message="The provider failed.")
_CUT_SHORT = pytest.mark.parametrize(
    "historical,closing",
    [(True, _INTERRUPTED), (False, _INTERRUPTED), (True, _FAILED), (False, _FAILED)],
    ids=["old-interrupted", "new-interrupted", "old-failed", "new-failed"],
)


def _events(payloads: list[Payload], turn_id: UUID | None = None) -> list[Event]:
    thread_id, turn_id = uuid4(), turn_id or uuid4()
    at = datetime(2026, 12, 16, tzinfo=UTC)
    return [
        Event(sequence=n, thread_id=thread_id, turn_id=turn_id, payload=payload, timestamp=at)
        for n, payload in enumerate(payloads, start=1)
    ]


@_WORKED
def test_a_step_summary_is_the_answer_after_the_last_tool_call(first: bool, answer: bool) -> None:
    assert last_message(_events(_worked(first, answer))) == _ANSWER


@_CUT_SHORT
def test_a_step_summary_leaves_out_an_answer_cut_short(
    historical: bool, closing: TurnInterrupted | TurnFailed
) -> None:
    assert last_message(_events(_cut_short(historical, closing))) == ""


def test_a_step_summary_leaves_out_the_draft_of_a_turn_still_open() -> None:
    assert last_message(_events(_cut_short(True, _FAILED)[:-1])) == ""


@_WORKED
def test_a_routine_run_shows_the_first_line_of_its_answer(first: bool, answer: bool) -> None:
    histories = routine_history(_events(_worked(first, answer, _ROUTINE)))

    last_run = histories.routines[_ROUTINE.name].last_run
    assert last_run is not None
    assert last_run.first_line == "Fixed it."


@_CUT_SHORT
def test_a_routine_run_cut_short_still_shows_what_it_said(
    historical: bool, closing: TurnInterrupted | TurnFailed
) -> None:
    histories = routine_history(_events(_cut_short(historical, closing, _ROUTINE)))

    last_run = histories.routines[_ROUTINE.name].last_run
    assert last_run is not None
    assert last_run.first_line == _PARTIAL


def _recap_prompt(tmp_path: Path, payloads: list[Payload]) -> str:
    async def scenario() -> str:
        event_log = EventLog(tmp_path / ".state")
        model = ScriptedRecapModel(
            RecapDraft(
                keep=False,
                description="Fixed a bug",
                subjects=("bug",),
                statements=(),
                happened="Fixed a bug.",
                decided="Nothing.",
                retrospective="Nothing.",
            ),
            input_tokens=3,
            output_tokens=1,
        )
        recap = RecapWriter(
            event_log,
            GraphStore(tmp_path),
            recap_instance(tmp_path, policy="every-turn"),
            model_factory=lambda _: model,
        )
        thread_id, turn_id = uuid4(), uuid4()
        for payload in payloads:
            await event_log.append(thread_id, turn_id, payload)
        recap.schedule(thread_id, turn_id)
        await asyncio.wait_for(recap.drain(), timeout=1)
        (message,) = model.calls[0]
        return message.text

    return asyncio.run(scenario())


@_WORKED
def test_a_recap_reads_each_message_of_the_turn(tmp_path: Path, first: bool, answer: bool) -> None:
    prompt = _recap_prompt(tmp_path, _worked(first, answer))

    assert f"# Assistant text\n{_FIRST}{_ANSWER}\n" in prompt


@_CUT_SHORT
def test_a_recap_leaves_out_an_answer_cut_short(
    tmp_path: Path, historical: bool, closing: TurnInterrupted | TurnFailed
) -> None:
    prompt = _recap_prompt(tmp_path, _cut_short(historical, closing))

    assert f"# Assistant text\n{_FIRST}\n" in prompt
    assert _PARTIAL not in prompt


def _dream_reports(tmp_path: Path, *turns: list[Payload]) -> list[str]:
    """The reports of the earlier reflection *turns* the next reflection's frame holds."""

    async def scenario() -> list[str]:
        instance = instance_at(tmp_path)
        log = EventLog(instance.manifest.state_dir)
        thread_id = uuid4()
        for payloads in turns:
            turn_id = uuid4()
            for payload in payloads:
                await log.append(thread_id, turn_id, payload)
        written = fact(instance, "Invoices go out late", ("billing",))
        await log.append(uuid4(), uuid4(), MemoryConsolidated(episodes=(), facts=(written,)))
        step = reflection_step(GraphStore(instance.path), log, _REFLECTION.name)
        frame = json.loads(await step.runnable.ainvoke({}))
        return [report["report"] for report in frame["dream_reports"]]

    return asyncio.run(scenario())


@_WORKED
def test_a_reflection_reads_its_earlier_report(tmp_path: Path, first: bool, answer: bool) -> None:
    assert _dream_reports(tmp_path, _worked(first, answer, _REFLECTION)) == [_ANSWER]


@_CUT_SHORT
def test_a_reflection_leaves_out_a_report_cut_short(
    tmp_path: Path, historical: bool, closing: TurnInterrupted | TurnFailed
) -> None:
    reports = _dream_reports(
        tmp_path,
        _worked(historical, historical, _REFLECTION),
        _cut_short(historical, closing, _REFLECTION),
    )

    assert reports == [_ANSWER]
