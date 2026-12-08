"""Fold routine firings and failure-policy markers from the event log."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from uuid import UUID

from kinby.contracts import (
    ApprovalRequested,
    CompletionOutcome,
    DeliveryArrival,
    Event,
    EventType,
    MessageDelta,
    RoutineFailureHandled,
    RoutineFailuresReset,
    RoutineLastRun,
    RoutineName,
    RoutineNotice,
    RoutineNoticeKind,
    RoutineOrigin,
    RoutineRunOutcome,
    SignalReceived,
    ToolCall,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnStarted,
    is_turn_closing,
)
from kinby.core.turn_metrics import TurnKey

#: The events the routine history folds, but for a run's text: only the run's own turn holds it.
ROUTINE_EVENTS = frozenset(
    {
        EventType.SIGNAL_RECEIVED,
        EventType.ROUTINE_FAILURE_HANDLED,
        EventType.ROUTINE_FAILURES_RESET,
        EventType.TURN_STARTED,
        EventType.APPROVAL_REQUESTED,
        EventType.TURN_COMPLETED,
        EventType.TURN_FAILED,
        EventType.TURN_INTERRUPTED,
    }
)


@dataclass(frozen=True)
class PendingDelivery:
    thread_id: UUID
    turn_id: UUID
    receipt_order: int
    origin: RoutineOrigin
    delivery: DeliveryArrival


@dataclass
class RoutineHistory:
    last_run: RoutineLastRun | None = None
    failure_count: int = 0
    last_failure: str | None = None
    notices: list[RoutineNotice] = field(default_factory=list)
    disable_notice: RoutineNotice | None = None
    pending: list[PendingDelivery] = field(default_factory=list)


@dataclass(frozen=True)
class UnhandledFailure:
    name: RoutineName
    event: Event
    count: int
    reason: str


@dataclass(frozen=True)
class RoutineHistories:
    routines: dict[RoutineName, RoutineHistory]
    failures: tuple[UnhandledFailure, ...]


def routine_history(events: Iterable[Event]) -> RoutineHistories:
    histories: dict[RoutineName, RoutineHistory] = {}
    runs: dict[TurnKey, tuple[RoutineName, RoutineLastRun]] = {}
    intakes: set[TurnKey] = set()
    texts: dict[TurnKey, str] = {}
    closed: set[TurnKey] = set()
    handled: set[TurnKey] = set()
    failures: dict[TurnKey, UnhandledFailure] = {}
    pending: dict[TurnKey, tuple[RoutineName, PendingDelivery]] = {}
    for receipt_order, event in enumerate(events):
        key = TurnKey(event.thread_id, event.turn_id)
        payload = event.payload
        if isinstance(payload, SignalReceived):
            if key in pending:
                continue
            item = PendingDelivery(
                thread_id=event.thread_id,
                turn_id=event.turn_id,
                receipt_order=receipt_order,
                origin=payload.origin,
                delivery=payload.delivery,
            )
            history = histories.setdefault(payload.origin.name, RoutineHistory())
            history.pending.append(item)
            pending[key] = payload.origin.name, item
        elif isinstance(payload, RoutineFailureHandled):
            if key not in handled and payload.notice is not None:
                history = histories.setdefault(payload.name, RoutineHistory())
                history.notices.append(payload.notice)
                if payload.notice.kind is RoutineNoticeKind.DISABLED:
                    history.disable_notice = payload.notice
            handled.add(key)
        elif isinstance(payload, RoutineFailuresReset):
            history = histories.setdefault(payload.name, RoutineHistory())
            history.failure_count = 0
            history.disable_notice = None
            failures = {key: f for key, f in failures.items() if f.name != payload.name}
        elif isinstance(payload, TurnStarted) and isinstance(payload.origin, RoutineOrigin):
            queued = pending.pop(key, None)
            if queued is not None:
                name, item = queued
                histories[name].pending.remove(item)
            if key in runs:
                continue
            run = RoutineLastRun(
                thread_id=event.thread_id,
                turn_id=event.turn_id,
                started_at=event.timestamp,
                outcome=RoutineRunOutcome.RUNNING,
            )
            runs[key] = payload.origin.name, run
            if payload.origin.intake:
                intakes.add(key)
            histories.setdefault(payload.origin.name, RoutineHistory()).last_run = run
            texts[key] = ""
        elif key in runs and key not in closed:
            name, run = runs[key]
            history = histories[name]
            match payload:
                case MessageDelta(text=delta):
                    texts[key] += delta
                    run.first_line = texts[key].split("\n", 1)[0]
                case ToolCall():
                    texts[key] = ""
                    run.first_line = ""
                case ApprovalRequested():
                    run.outcome = RoutineRunOutcome.PARKED
                case TurnCompleted(outcome=outcome):
                    run.outcome = RoutineRunOutcome(outcome.value)
                    # A line's intake runs no model, so its every completed firing did all its work.
                    if outcome is CompletionOutcome.WORK or key in intakes:
                        history.failure_count = 0
                        history.disable_notice = None
                        failures = {key: f for key, f in failures.items() if f.name != name}
                case TurnFailed(message=reason):
                    run.outcome = RoutineRunOutcome.FAILED
                    history.failure_count += 1
                    history.last_failure = reason
                    failures[key] = UnhandledFailure(name, event, history.failure_count, reason)
                case TurnInterrupted():
                    run.outcome = RoutineRunOutcome.INTERRUPTED
            if is_turn_closing(payload):
                closed.add(key)
    return RoutineHistories(
        histories, tuple(f for key, f in failures.items() if key not in handled)
    )
