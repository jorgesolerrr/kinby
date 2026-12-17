"""The assistant's messages in the events of the transcript store, whether it holds them as
historical deltas or as completed messages (ADR 0141)."""

from collections.abc import Iterable, Iterator
from uuid import uuid5

from kinby.contracts import (
    Event,
    MessageCompleted,
    MessageDelta,
    MessageStatus,
    ModelCompleted,
    Payload,
    ToolCall,
    TurnFailed,
    TurnInterrupted,
    is_turn_closing,
)
from kinby.core.turn_metrics import TurnKey


def with_messages(events: Iterable[Event]) -> Iterator[Event]:
    """*events* with each run of historical deltas read as the message.completed it stands for,
    in the place of its last delta.

    The run ends with its model call, at a tool call, or with its turn, which gives it the status
    of an interrupted or failed turn. A run whose turn is still open is a draft, and is left out.
    """
    drafts: dict[TurnKey, list[Event]] = {}
    for event in events:
        key = TurnKey(event.thread_id, event.turn_id)
        payload = event.payload
        if isinstance(payload, MessageDelta):
            drafts.setdefault(key, []).append(event)
            continue
        if isinstance(payload, ModelCompleted | ToolCall) or is_turn_closing(payload):
            draft = drafts.pop(key, [])
            text = "".join(
                delta.payload.text for delta in draft if isinstance(delta.payload, MessageDelta)
            )
            if text:
                message = MessageCompleted(
                    message_id=uuid5(event.turn_id, str(draft[0].sequence)),
                    text=text,
                    status=_status(payload),
                )
                yield draft[-1].model_copy(update={"payload": message})
        yield event


def _status(ending: Payload) -> MessageStatus:
    match ending:
        case TurnInterrupted():
            return MessageStatus.INTERRUPTED
        case TurnFailed():
            return MessageStatus.FAILED
        case _:
            return MessageStatus.COMPLETED
