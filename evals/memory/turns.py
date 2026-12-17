"""Run memory eval turns through kinby's dispatcher, outside Inspect so tests can script them."""

import asyncio
import tomllib
from collections.abc import Callable, Sequence
from contextlib import aclosing
from pathlib import Path
from typing import Protocol
from uuid import UUID

from pydantic import ConfigDict, TypeAdapter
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
    StreamUpdate,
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
_DENY_TIMEOUT_SECONDS = 5


class EvalModel(ChatModel, RecapModel, Protocol):
    """A model that runs the turns and writes their recaps, as Inspect's active model does."""


type EvalModelFactory = Callable[[str], EvalModel]


class MemoryEvalError(RuntimeError):
    """Report a failure while running a memory eval case."""


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class MemoryTurn:
    thread: str
    message: str


@dataclass(frozen=True)
class TurnsRun:
    events: list[Event]
    answer: str
    #: The last turn's memory tokens, counting the profile and standing facts it started with.
    memory_tokens: float


def load_case[T](case_path: Path, adapter: TypeAdapter[T]) -> T:
    return adapter.validate_python(
        tomllib.loads((case_path / "case.toml").read_text(encoding="utf-8"))
    )


async def run_turns(
    instance_path: Path,
    turns: Sequence[MemoryTurn],
    model_factory: EvalModelFactory,
    memory_delivery: MemoryDelivery = MemoryDelivery.NONE,
    recalled: tuple[NodeId, ...] = (),
) -> TurnsRun:
    """Run *turns* in order, each recalling the *recalled* facts its message brings, draining the
    recap after each, and denying every approval a turn asks for."""
    instance = load_instance(instance_path)
    event_log = EventLog(instance.manifest.state_dir)
    graph = GraphStore(instance.path)
    runner = LangGraphRunner(instance, model_factory=model_factory, memory_delivery=memory_delivery)
    recap = RecapWriter(
        event_log,
        graph,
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
    profile_path = instance_path / MEMORY_DIR / PROFILE_NAME
    threads: dict[str, UUID] = {}
    last_turn: UUID | None = None
    last_profile = ""
    last_standing = ""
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
        # Snapshot before the turn starts, as prepare_for_turn freezes both for its system prompt.
        last_profile = profile_path.read_text(encoding="utf-8").strip("\r\n")
        last_standing = standing_facts(graph).section or ""
        last_turn, answer = await _run_turn(
            client, event_log, thread_id, case_turn.message, recalled
        )
        await recap.drain()
    events = sorted(
        (event for thread_id in threads.values() for event in event_log.thread_events(thread_id)),
        key=lambda event: event.timestamp,
    )
    if last_turn is None:
        raise MemoryEvalError("The memory eval recorded no started turn.")
    return TurnsRun(
        events=events,
        answer=answer,
        memory_tokens=_memory_token_estimate(events, last_turn, last_profile, last_standing),
    )


async def _run_turn(
    client: ContractClient,
    event_log: EventLog,
    thread_id: UUID,
    message: str,
    recalled: tuple[NodeId, ...],
) -> tuple[UUID, str]:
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
            if isinstance(item, StreamUpdate) or item.turn_id != accepted.turn_id:
                continue
            if isinstance(item.payload, MessageDelta):
                answer.append(item.payload.text)
            elif isinstance(item.payload, ApprovalRequested):
                await _deny(client, thread_id, item.payload.approval_id)
            elif isinstance(item.payload, TurnCompleted):
                return accepted.turn_id, "".join(answer)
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
    try:
        async with asyncio.timeout(_DENY_TIMEOUT_SECONDS):
            while isinstance(
                denied := await client.call(THREAD_APPROVAL_RESPOND, command), ErrorEnvelope
            ):
                # The turn that asked may still be parking.
                if denied.code is not ErrorCode.THREAD_BUSY:
                    raise MemoryEvalError(f"Could not deny an eval approval: {denied.message}")
                await asyncio.sleep(0.01)
    except TimeoutError as error:
        raise MemoryEvalError("Timed out waiting to deny an eval approval.") from error


def started_turns(events: Sequence[Event]) -> list[Event]:
    return [event for event in events if isinstance(event.payload, TurnStarted)]


def last_started_turn(events: Sequence[Event]) -> UUID:
    started = started_turns(events)
    if not started:
        raise MemoryEvalError("The memory eval recorded no started turn.")
    return started[-1].turn_id


def _memory_token_estimate(
    events: Sequence[Event],
    turn_id: UUID,
    profile: str,
    standing: str,
) -> float:
    record = next(
        (record for record in turn_metrics(events).records if record.turn_id == turn_id),
        None,
    )
    if record is None:
        raise MemoryEvalError("The memory eval recorded no closed turn metrics.")
    # The runtime counts neither without a tokenizer, and the eval runs without one.
    return record.memory_tokens + (len(profile) + len(standing)) / CHARACTERS_PER_TOKEN
