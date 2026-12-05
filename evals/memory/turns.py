"""Run memory eval turns through kinby's dispatcher, outside Inspect so tests can script them."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import ConfigDict
from pydantic.dataclasses import dataclass

from kinby.cli.client import ContractClient
from kinby.contracts import (
    THREAD_APPROVAL_RESPOND,
    THREAD_CREATE,
    THREAD_SUBSCRIBE,
    THREAD_TURN_START,
    ApprovalDecision,
    ApprovalRequested,
    ErrorCode,
    ErrorEnvelope,
    Event,
    MemoryRecalled,
    MessageDelta,
    NodeId,
    Scope,
    ThreadApprovalRespondCommand,
    ThreadCreateCommand,
    ThreadSubscribeCommand,
    ThreadTurnStartCommand,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnStarted,
)
from kinby.core.dispatcher import TurnConfig, build_dispatcher
from kinby.core.events import EventLog
from kinby.core.turn_metrics import turn_metrics
from kinby.core.turn_runner import ChatModel, LangGraphRunner
from kinby.instance import load_instance
from kinby.instance.layout import MEMORY_DIR, PROFILE_NAME
from kinby.memory import GraphStore, MemoryDelivery, RecapWriter
from kinby.memory.delivery import standing_facts
from kinby.memory.recap import RecapModel

CHARACTERS_PER_TOKEN = 4
_SCOPES = tuple(Scope)
_DENIAL = "Nobody answers approvals in this eval."


class EvalModel(ChatModel, RecapModel, Protocol):
    """A model that runs the turns and writes their recaps, as Inspect's active model does."""


type EvalModelFactory = Callable[[str], EvalModel]


class MemoryEvalError(RuntimeError):
    """Report a failure while running a memory eval case."""


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class MemoryTurn:
    thread: str
    message: str


async def run_turns(
    instance_path: Path,
    turns: Sequence[MemoryTurn],
    model_factory: EvalModelFactory,
    memory_delivery: MemoryDelivery = MemoryDelivery.NONE,
    recalled: tuple[NodeId, ...] = (),
) -> tuple[list[Event], str]:
    """Run *turns* in order, each recalling the *recalled* facts its message brings, draining the
    recap after each, and denying every approval a turn asks for."""
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    runner = LangGraphRunner(instance, model_factory=model_factory, memory_delivery=memory_delivery)
    recap = RecapWriter(
        event_log,
        GraphStore(instance.path),
        instance,
        model_factory=model_factory,
    )
    dispatcher = build_dispatcher(
        instance.manifest.state_dir,
        event_log=event_log,
        turns=TurnConfig(
            runner.prepare_for_turn,
            runner.permission_ceiling,
            runner,
            recap,
        ),
    )
    client = ContractClient(dispatcher.dispatch, dispatcher.subscribe, _SCOPES)
    threads: dict[str, UUID] = {}
    answer = ""
    for case_turn in turns:
        thread_id = threads.get(case_turn.thread)
        if thread_id is None:
            created = await client.call(
                THREAD_CREATE,
                ThreadCreateCommand(title=f"memory eval: {case_turn.thread}"),
            )
            if isinstance(created, ErrorEnvelope):
                raise MemoryEvalError(f"Could not create eval thread: {created}")
            thread_id = created.id
            threads[case_turn.thread] = thread_id
        answer = await _run_turn(client, event_log, thread_id, case_turn.message, recalled)
        await recap.drain()
    events = sorted(
        (event for thread_id in threads.values() for event in event_log.thread_events(thread_id)),
        key=lambda event: event.timestamp,
    )
    return events, answer


async def _run_turn(
    client: ContractClient,
    event_log: EventLog,
    thread_id: UUID,
    message: str,
    recalled: tuple[NodeId, ...],
) -> str:
    accepted = await client.call(
        THREAD_TURN_START,
        ThreadTurnStartCommand(thread_id=thread_id, message=message),
    )
    if isinstance(accepted, ErrorEnvelope):
        raise MemoryEvalError(f"Could not start eval turn: {accepted}")
    if recalled:
        await event_log.append(thread_id, accepted.turn_id, MemoryRecalled(nodes=recalled))

    stream = await client.subscribe(
        THREAD_SUBSCRIBE,
        ThreadSubscribeCommand(thread_id=thread_id, after_sequence=accepted.sequence),
    )
    if isinstance(stream, ErrorEnvelope):
        raise MemoryEvalError(f"Could not subscribe to eval turn: {stream.message}")
    answer: list[str] = []
    async with aclosing(stream.items) as items:
        async for item in items:
            if isinstance(item, ErrorEnvelope):
                raise MemoryEvalError(f"Eval turn stream failed: {item.message}")
            if item.turn_id != accepted.turn_id:
                continue
            if isinstance(item.payload, MessageDelta):
                answer.append(item.payload.text)
            elif isinstance(item.payload, ApprovalRequested):
                await _deny(client, thread_id, item.payload.approval_id)
            elif isinstance(item.payload, TurnCompleted):
                return "".join(answer)
            elif isinstance(item.payload, TurnFailed):
                raise MemoryEvalError(f"Eval turn failed: {item.payload.message}")
            elif isinstance(item.payload, TurnInterrupted):
                raise MemoryEvalError("Eval turn was interrupted.")
    raise MemoryEvalError("Eval turn subscription ended before the turn closed.")


async def _deny(client: ContractClient, thread_id: UUID, approval_id: UUID) -> None:
    command = ThreadApprovalRespondCommand(
        thread_id=thread_id,
        approval_id=approval_id,
        decision=ApprovalDecision.DENY,
        reason=_DENIAL,
    )
    while isinstance(denied := await client.call(THREAD_APPROVAL_RESPOND, command), ErrorEnvelope):
        # The turn that asked may still be parking.
        if denied.code is not ErrorCode.THREAD_BUSY:
            raise MemoryEvalError(f"Could not deny an eval approval: {denied.message}")
        await asyncio.sleep(0.01)


def last_started_turn(events: Sequence[Event]) -> UUID:
    turn_id = next(
        (event.turn_id for event in reversed(events) if isinstance(event.payload, TurnStarted)),
        None,
    )
    if turn_id is None:
        raise MemoryEvalError("The memory eval recorded no started turn.")
    return turn_id


def memory_token_estimate(
    instance_path: Path,
    events: Sequence[Event],
    turn_id: UUID,
) -> float:
    record = next(
        (record for record in turn_metrics(events).records if record.turn_id == turn_id),
        None,
    )
    if record is None:
        raise MemoryEvalError("The memory eval recorded no closed turn metrics.")
    profile_path = instance_path / MEMORY_DIR / PROFILE_NAME
    profile = profile_path.read_text(encoding="utf-8").strip("\r\n")
    # The runtime counts neither without a tokenizer, and the eval runs without one.
    standing = standing_facts(GraphStore(instance_path)).section or ""
    return record.memory_tokens + (len(profile) + len(standing)) / CHARACTERS_PER_TOKEN
