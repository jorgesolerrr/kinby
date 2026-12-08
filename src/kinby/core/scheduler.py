"""Schedule routine wakes from their files and canonical turn history, and reminder wakes from
the instance database."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from cronsim import CronSim

from kinby.contracts import (
    AcceptedResult,
    ConfigActor,
    ConfigFile,
    CronSchedule,
    DeliveryArrival,
    DeliveryId,
    NotificationRaised,
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderListCommand,
    ReminderListResult,
    ReminderOrigin,
    ReminderSummary,
    ReminderTrigger,
    ReminderUpdateCommand,
    RoutineFailureHandled,
    RoutineFailuresReset,
    RoutineListCommand,
    RoutineListResult,
    RoutineName,
    RoutineNotice,
    RoutineNoticeKind,
    RoutineOrigin,
    RoutineRunCommand,
    RoutineRunOutcome,
    RoutineSummary,
    RoutineTrigger,
    SignalReceived,
    SignalSummary,
    accepted,
)
from kinby.core.clock import utc_now
from kinby.core.errors import (
    BudgetExceeded,
    InstanceBusy,
    InstanceDraining,
    ModelUnpriced,
    RoutineNotFound,
)
from kinby.core.events import EventLog
from kinby.core.reminders import FAILURE_EVENTS, ReminderStore, unnotified_failures
from kinby.core.routine_history import (
    ROUTINE_EVENTS,
    PendingDelivery,
    RoutineHistory,
    routine_history,
)
from kinby.core.threads import ThreadStore, first_message_title
from kinby.core.turns import Turns
from kinby.instance import Instance, ManifestError, inspect_instance
from kinby.instance.config_changes import recorded_change
from kinby.instance.layout import ROUTINES_DIR
from kinby.instance.routine_grants import RoutineGrants
from kinby.plugins.notify import (
    NOTIFICATION_EVENTS,
    UNTITLED,
    pending_notifications,
    raise_recorded,
    raises_notifications,
)
from kinby.plugins.routines import Routine, disable_routine, load_routine, load_routines

#: The failed firings in a row after which the failure policy disables a routine.
DISABLE_AFTER = 10
#: The headers a delivery's arrival keeps, which say what arrived.
_NAMED_HEADERS = ("x-github-event",)


@dataclass(frozen=True)
class SchedulerConfig:
    instance: Instance
    clock: Callable[[], datetime] = utc_now


@dataclass(frozen=True)
class ArmedRoutine:
    schedule: CronSchedule
    time: datetime


@dataclass(frozen=True, kw_only=True)
class Delivery:
    """A delivery as it arrived, its body included."""

    headers: Mapping[str, str]
    content_type: str
    body: str
    delivery_id: DeliveryId | None = None
    received_at: datetime

    def arrival(self) -> DeliveryArrival:
        """What the transcript store keeps of the delivery (ADR 0117)."""
        body = self.body.encode()
        headers = {name.lower(): value for name, value in self.headers.items()}
        return DeliveryArrival(
            delivery_id=self.delivery_id,
            content_type=self.content_type,
            size=len(body),
            sha256=sha256(body).hexdigest(),
            headers={name: headers[name] for name in _NAMED_HEADERS if name in headers},
            action=self._action(),
            received_at=self.received_at,
        )

    def _action(self) -> str | None:
        if self.content_type.partition(";")[0].strip().lower() != "application/json":
            return None
        try:
            body = json.loads(self.body)
        except json.JSONDecodeError:
            return None
        action = body.get("action") if isinstance(body, dict) else None
        return action if isinstance(action, str) else None


@dataclass(frozen=True)
class DeliveryReceipt:
    accepted: AcceptedResult
    repeated: bool


class Scheduler:
    def __init__(
        self,
        config: SchedulerConfig,
        log: EventLog,
        store: ThreadStore,
        turns: Turns,
    ) -> None:
        self._instance = config.instance
        self._clock = config.clock
        self._started_at = self._clock()
        self._log = log
        self._store = store
        self._turns = turns
        self._reminders = ReminderStore(self._instance.manifest.state_dir, log)
        self._armed: dict[RoutineName, ArmedRoutine] = {}
        self._pass = asyncio.Lock()
        self._changed = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        routines, _ = load_routines(self._instance)
        history = routine_history(self._log.events_of(ROUTINE_EVENTS)).routines
        self._armed = self._arm(routines, catch_up_from=history)

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._work())

    def schedule(self) -> None:
        self._changed.set()

    async def stop(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    def close(self) -> None:
        """Take no new turns and fire no more routines. Work already accepted keeps going."""
        self._turns.close()

    async def interrupt(self) -> None:
        await self._turns.interrupt_routines()

    async def interrupt_all(self) -> None:
        """Interrupt every live turn and parked approval: only a force stop asks for this."""
        await self._turns.interrupt_all()

    async def receive(
        self,
        name: RoutineName,
        delivery: Delivery,
        trigger: RoutineTrigger,
    ) -> DeliveryReceipt:
        async with self._instance.routine_lock:
            if load_routine(self._instance, name) is None:
                raise RoutineNotFound(f'Routine "{name}" was not found.')
            return await self._receive(name, delivery, trigger)

    async def _receive(
        self,
        name: RoutineName,
        delivery: Delivery,
        trigger: RoutineTrigger,
    ) -> DeliveryReceipt:
        if delivery.delivery_id is not None:
            event = self._log.delivery(name, delivery.delivery_id)
            if event is not None:
                return DeliveryReceipt(accepted(event), repeated=True)
        origin = RoutineOrigin(
            name=name,
            trigger=trigger,
            delivery_id=delivery.delivery_id,
        )
        title_suffix = delivery.delivery_id or self._local_minute(delivery.received_at)
        thread = self._store.create(f"{name} · {title_suffix}")
        event = await self._log.append_delivery(
            thread.id,
            uuid4(),
            SignalReceived(origin=origin, delivery=delivery.arrival()),
            delivery.body,
        )
        self.schedule()
        return DeliveryReceipt(accepted(event), repeated=False)

    async def _work(self) -> None:
        while True:
            self._changed.clear()
            try:
                await self.tick()
            except Exception:
                logging.getLogger(__name__).exception("The scheduler pass failed.")
                delay = 60.0
            else:
                # A live routine fires once its run ends, whose close schedules the next pass.
                live = self._turns.live_routines()
                due = [armed.time for name, armed in self._armed.items() if name not in live]
                reminder = self._reminders.next_due(self._turns.busy_threads())
                if reminder is not None:
                    due.append(reminder)
                delay = min(
                    (max(0.0, (time - self._clock()).total_seconds()) for time in due),
                    default=60.0,
                )
                delay = min(delay, 60.0)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout=delay)

    def _next(self, schedule: CronSchedule, after: datetime) -> datetime:
        zone = self._instance.manifest.routines.timezone
        return next(CronSim(schedule, after.astimezone(zone))).astimezone(UTC)

    def _local_minute(self, time: datetime) -> str:
        zone = self._instance.manifest.routines.timezone
        return f"{time.astimezone(zone):%Y-%m-%d %H:%M %Z}"

    def _arm(
        self,
        routines: Sequence[Routine],
        catch_up_from: Mapping[RoutineName, RoutineHistory],
    ) -> dict[RoutineName, ArmedRoutine]:
        armed = {}
        for routine in routines:
            if not routine.enabled or not routine.schedule:
                continue
            current = self._armed.get(routine.name)
            if current is None or current.schedule != routine.schedule:
                last = catch_up_from.get(routine.name, RoutineHistory()).last_run
                can_catch_up = (
                    last is not None
                    and last.outcome is not RoutineRunOutcome.INTERRUPTED
                    and routine.catch_up
                )
                after = last.started_at if can_catch_up else self._clock()
                current = ArmedRoutine(routine.schedule, self._next(routine.schedule, after))
            armed[routine.name] = current
        return armed

    async def list(self, command: RoutineListCommand) -> RoutineListResult:
        routines, warnings = load_routines(self._instance)
        await self._reset_failures(routines)
        history = routine_history(self._log.events_of(ROUTINE_EVENTS)).routines
        self._armed = self._arm(routines, catch_up_from={})
        result = []
        for routine in routines:
            record = history.get(routine.name, RoutineHistory())
            last = record.last_run
            if last is not None:
                # Its first line is folded from its own turn, the one read that holds its text.
                turn = routine_history(self._log.turn_events(last.turn_id))
                last = turn.routines[routine.name].last_run
            result.append(
                RoutineSummary(
                    name=routine.name,
                    description=routine.description,
                    schedule=routine.schedule,
                    enabled=routine.enabled,
                    mode=routine.mode,
                    last_run=last,
                    failure_count=record.failure_count,
                    last_failure=record.last_failure,
                    notices=record.notices,
                    next_run=(
                        self._armed[routine.name].time if routine.name in self._armed else None
                    ),
                    signal=(
                        SignalSummary(
                            path=f"/signals/{routine.name}",
                            auth=routine.signal.auth,
                        )
                        if routine.signal is not None
                        else None
                    ),
                    pending=len(record.pending),
                    code_step=routine.code_step.name if routine.code_step is not None else None,
                )
            )
        return RoutineListResult(routines=result, warnings=warnings)

    async def list_reminders(self, command: ReminderListCommand) -> ReminderListResult:
        return self._reminders.list(command)

    async def create_reminder(self, command: ReminderCreateCommand) -> ReminderSummary:
        if command.thread_id is not None:
            self._turns.require_thread(command.thread_id)
        reminder = self._reminders.create(
            command, zone=self._instance.manifest.routines.timezone, now=self._clock()
        )
        self.schedule()
        return reminder

    async def update_reminder(self, command: ReminderUpdateCommand) -> ReminderSummary:
        reminder = self._reminders.update(
            command, zone=self._instance.manifest.routines.timezone, now=self._clock()
        )
        self.schedule()
        return reminder

    async def cancel_reminder(self, command: ReminderCancelCommand) -> ReminderSummary:
        reminder = self._reminders.cancel(command)
        self.schedule()
        return reminder

    async def run(self, command: RoutineRunCommand) -> AcceptedResult:
        # Before the payload is persisted: a manual run is new work, whatever it carries.
        self._turns.require_admitting()
        routines, _ = load_routines(self._instance)
        routine = next((r for r in routines if r.name == command.name), None)
        if routine is None:
            raise RoutineNotFound(f'Routine "{command.name}" was not found.')
        await self._reset_failures([routine])
        if command.payload is not None:
            receipt = await self.receive(
                routine.name,
                Delivery(
                    headers={"content-type": command.payload.content_type},
                    content_type=command.payload.content_type,
                    body=command.payload.body,
                    received_at=self._clock(),
                ),
                RoutineTrigger.MANUAL,
            )
            return receipt.accepted
        return await self._fire(routine, RoutineTrigger.MANUAL)

    async def _start(self, delivery: PendingDelivery, origin: RoutineOrigin) -> AcceptedResult:
        """Start the delivery's turn with its body, which is not kept after (ADR 0117)."""
        accepted = await self._turns.wake_recorded(
            delivery.thread_id,
            delivery.turn_id,
            delivery.delivery.reference,
            origin,
            self._log.waiting_body(delivery.turn_id),
        )
        self._log.drop_waiting_body(delivery.turn_id)
        return accepted

    async def _fire(self, routine: Routine, trigger: RoutineTrigger) -> AcceptedResult:
        now = self._clock()
        origin = RoutineOrigin(
            name=routine.name,
            trigger=trigger,
            dreaming_stage=routine.is_dreaming_stage,
            intake=routine.is_intake,
        )
        self._turns.require_available()
        self._turns.require_routine_idle(routine.name, "run")
        accepted = await self._turns.wake_new_thread(
            f"{routine.name} · {self._local_minute(now)}", routine.prompt, origin
        )
        if routine.enabled and routine.schedule:
            self._armed[routine.name] = ArmedRoutine(
                routine.schedule, self._next(routine.schedule, now)
            )
        return accepted

    async def _fire_reminder(self, reminder: ReminderSummary) -> None:
        trigger = (
            ReminderTrigger.CATCH_UP
            if reminder.due_at < self._started_at
            else ReminderTrigger.SCHEDULED
        )
        origin = ReminderOrigin(
            reminder_id=reminder.id, scheduled_for=reminder.due_at, trigger=trigger
        )
        try:
            await self._turns.wake_claimed(
                reminder.thread_id,
                reminder.title,
                reminder.prompt,
                origin,
                lambda thread_id, turn_id: self._reminders.claim(
                    reminder.id, thread_id, turn_id, self._clock()
                ),
            )
        except (BudgetExceeded, ModelUnpriced) as refusal:
            await self._refuse_reminder(reminder, str(refusal))

    def _reread_manifest(self) -> None:
        """Take the routines timezone from kinby.toml as it is now, or keep the last valid one."""
        try:
            manifest = inspect_instance(
                self._instance.path, matching_rule=self._instance.matching_rule
            ).manifest
        except ManifestError:
            return
        if manifest.routines != self._instance.manifest.routines:
            # Every armed time was read in the old zone.
            self._armed = {}
        self._instance = replace(self._instance, manifest=manifest)

    async def tick(self) -> None:
        """Start the oldest ready work, and pass again at once after it for the rest."""
        # Due work a revert refuses stays due, so a pass during one would come round at once.
        await self._turns.wait_reverted()
        async with self._pass:
            self._reread_manifest()
            await self._handle_failures()
            await self._raise_notifications()
            routines, _ = load_routines(self._instance)
            histories = routine_history(self._log.events_of(ROUTINE_EVENTS))
            history = histories.routines
            self._armed = self._arm(routines, catch_up_from={})
            disabled = {routine.name for routine in routines if not routine.enabled}
            # A routine never runs twice at once, though a parked run lets the next one in.
            live = self._turns.live_routines()
            pending = [
                item
                for record in history.values()
                for item in record.pending
                if item.origin.name not in live
                and (
                    item.origin.name not in disabled or item.origin.trigger is RoutineTrigger.MANUAL
                )
            ]
            delivery = min(pending, key=lambda item: item.receipt_order) if pending else None
            due = [
                (armed.time, routine, armed)
                for routine in routines
                if routine.name not in live
                and (armed := self._armed.get(routine.name)) is not None
                and armed.time <= self._clock()
            ]
            scheduled = min(due, key=lambda item: item[0]) if due else None
            reminder = self._reminders.next_ready(self._clock(), self._turns.busy_threads())
            waiting = [] if delivery is None else [delivery.delivery.received_at]
            if scheduled is not None:
                waiting.append(scheduled[0])
            rearm = None
            # The reminder still waiting behind the work chosen, which a refusal of it reaches.
            behind = reminder
            if reminder is not None and all(reminder.due_at < time for time in waiting):
                firing = self._fire_reminder(reminder)
                behind = None
            elif delivery is not None and (
                scheduled is None or delivery.delivery.received_at <= scheduled[0]
            ):
                target = next(
                    (routine for routine in routines if routine.name == delivery.origin.name), None
                )
                origin = delivery.origin.model_copy(
                    update={
                        "trigger": RoutineTrigger.SIGNAL,
                        "dreaming_stage": target is not None and target.is_dreaming_stage,
                        "intake": target is not None and target.is_intake,
                    }
                )
                firing = self._start(delivery, origin)
            elif scheduled is not None:
                _, routine, armed = scheduled
                trigger = (
                    RoutineTrigger.CATCH_UP
                    if armed.time < self._started_at
                    else RoutineTrigger.SCHEDULED
                )
                firing = self._fire(routine, trigger)
                rearm = routine.name, armed
            else:
                return
            try:
                try:
                    await firing
                except BudgetExceeded, ModelUnpriced:
                    if rearm is not None:
                        name, armed = rearm
                        self._armed[name] = ArmedRoutine(
                            armed.schedule, self._next(armed.schedule, self._clock())
                        )
                    if behind is None:
                        return
                    # The refused work stays waiting, and a reminder behind it would wait with it.
                    await self._fire_reminder(behind)
            except InstanceBusy, InstanceDraining:
                return
            self.schedule()

    async def _refuse_reminder(self, reminder: ReminderSummary, reason: str) -> None:
        """Fail the reminder, which held until the budget renews would fire stale hours later
        (ADR 0136), and tell the user in its thread, or in a fresh one the notification opens."""
        self._reminders.fail(reminder.id, reason)
        if not raises_notifications():
            return
        thread_id = (
            reminder.thread_id
            or self._store.create(reminder.title or first_message_title(reminder.prompt)).id
        )
        await self._notify(
            thread_id,
            uuid4(),
            "Reminder not fired",
            f"{reason} kinby marked the reminder failed rather than fire it late.",
        )

    async def _notify_failed_reminders(self) -> None:
        """Tell the user once of each reminder turn that failed. kinby never fires it again."""
        if not raises_notifications():
            return
        for failure, reason in unnotified_failures(self._log.events_of(FAILURE_EVENTS)):
            await self._notify(
                failure.thread_id,
                failure.turn_id,
                "Reminder failed",
                f"{reason} kinby does not fire the reminder again.",
            )

    async def _notify(self, thread_id: UUID, turn_id: UUID, title: str, text: str) -> None:
        thread = self._store.thread(thread_id)
        source = thread.title if thread is not None and thread.title else UNTITLED
        await self._log.append(
            thread_id, turn_id, NotificationRaised(source=source, title=title, text=text)
        )

    async def _raise_notifications(self) -> None:
        """Raise each notification the hub has not answered, until one finds it out of reach."""
        for recorded in pending_notifications(self._log.events_of(NOTIFICATION_EVENTS)):
            answer = await raise_recorded(recorded)
            if answer is None:
                return
            await self._log.append(recorded.thread_id, recorded.turn_id, answer)

    async def _reset_failures(self, routines: Sequence[Routine]) -> None:
        history = routine_history(self._log.events_of(ROUTINE_EVENTS)).routines
        for routine in routines:
            notice = history.get(routine.name, RoutineHistory()).disable_notice
            if routine.enabled and notice is not None:
                await self._log.append(
                    notice.thread_id, notice.turn_id, RoutineFailuresReset(name=routine.name)
                )

    async def _handle_failures(self) -> None:
        routines, _ = load_routines(self._instance)
        await self._reset_failures(routines)
        history = routine_history(self._log.events_of(ROUTINE_EVENTS))
        by_name = {routine.name: routine for routine in routines}
        for failure in history.failures:
            notice = notification = None
            routine = by_name.get(failure.name)
            if failure.count >= DISABLE_AFTER and routine is not None and routine.enabled:
                with recorded_change(
                    self._instance,
                    ConfigFile(f"{ROUTINES_DIR}/{failure.name}"),
                    ConfigActor.FAILURE_POLICY,
                    thread_id=failure.event.thread_id,
                    turn_id=failure.event.turn_id,
                ):
                    disable_routine(routine)
                RoutineGrants(self._instance.manifest.state_dir).clear(failure.name)
                by_name.pop(failure.name)
                notice = RoutineNotice(
                    kind=RoutineNoticeKind.DISABLED,
                    message=f'Routine "{failure.name}" disabled after '
                    f"{failure.count} failed firings: {failure.reason}",
                    thread_id=failure.event.thread_id,
                    turn_id=failure.event.turn_id,
                )
                notification = NotificationRaised(
                    source=failure.name,
                    title=f'Routine "{failure.name}" disabled',
                    text=f"It failed {failure.count} times in a row, so kinby turned it off.",
                )
            elif failure.count == 1:
                notice = RoutineNotice(
                    kind=RoutineNoticeKind.FIRST_FAILURE,
                    message=f'Routine "{failure.name}" failed: {failure.reason}',
                    thread_id=failure.event.thread_id,
                    turn_id=failure.event.turn_id,
                )
                notification = NotificationRaised(
                    source=failure.name,
                    title=f'Routine "{failure.name}" failed',
                    text=f"kinby disables it after {DISABLE_AFTER} failures in a row.",
                )
            await self._log.append(
                failure.event.thread_id,
                failure.event.turn_id,
                RoutineFailureHandled(name=failure.name, notice=notice),
            )
            if notification is not None and raises_notifications():
                await self._log.append(failure.event.thread_id, failure.event.turn_id, notification)
        await self._notify_failed_reminders()

    async def drain(self) -> None:
        async with self._pass:
            await self._turns.drain()
            await self._handle_failures()

    async def wait_idle(self) -> None:
        """Wait for every live turn, including a resumed approval, to finish, then take no more
        approval answers. A parked approval stays parked.

        Holds no lock while it waits, so a force stop can still escalate a closed instance.
        """
        await self._turns.seal()
        await self.stop()
        await self.drain()
