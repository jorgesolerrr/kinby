"""Run one model turn and record its client-facing events."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

from kinby.contracts import (
    AcceptedResult,
    ApprovalDecision,
    ApprovalRequested,
    CompletionOutcome,
    ErrorCode,
    Event,
    HomeInstanceOrigin,
    ModelCompleted,
    ModePinned,
    Origin,
    Payload,
    PermissionMode,
    ProfileVersion,
    PromptVersion,
    RoutineName,
    RoutineOrigin,
    SkillName,
    SystemPrompt,
    ThreadApprovalRespondCommand,
    ThreadAskCommand,
    ThreadModeSetCommand,
    ThreadTakeoverResumeCommand,
    ThreadTurnDiffCommand,
    ThreadTurnDiffResult,
    ThreadTurnInterruptCommand,
    ThreadTurnListCommand,
    ThreadTurnListResult,
    ThreadTurnRevertCommand,
    ThreadTurnRevertPreviewCommand,
    ThreadTurnRevertPreviewResult,
    ThreadTurnStartCommand,
    ThreadTurnTargetListCommand,
    ThreadTurnTargetListResult,
    TokenTotals,
    TreeId,
    TurnCompleted,
    TurnFailed,
    TurnInterrupted,
    TurnStarted,
    TurnTarget,
    UploadPath,
    UserOrigin,
    WorkspaceReverted,
    accepted,
    is_turn_closing,
)
from kinby.core.budgets import DailyBudget, check_daily_budget
from kinby.core.errors import (
    ApprovalNotFound,
    CoreError,
    GrantOutsideRoutine,
    InstanceBusy,
    InstanceDraining,
    InvalidParkedTurn,
    NoActiveTurn,
    NotAnUpload,
    PermissionDenied,
    ReadOnlyMarkRefused,
    RoutinesRunning,
    SkillNotFound,
    SnapshotUnavailable,
    TakeoverNotFound,
    ThreadBusy,
    ThreadNotFound,
    TurnInterruptedError,
    TurnNotFound,
)
from kinby.core.events import EventLog
from kinby.core.gate import AUTHORED_RULE
from kinby.core.pricing import token_cost
from kinby.core.snapshots import (
    SnapshotBoundary,
    SnapshotError,
    SnapshotStore,
    snapshot_ref,
)
from kinby.core.threads import (
    PARKING_EVENTS,
    PendingTakeover,
    ThreadStore,
    first_message_title,
    parked_on,
    pending_approval,
    pending_takeover,
    pinned_mode,
)
from kinby.core.uploads import names_upload
from kinby.instance import Budgets, ModelName, ModelPrice
from kinby.instance.permissions import constrain_mode, exceeds_ceiling
from kinby.plugins.browser import BrowserService

logger = logging.getLogger(__name__)

# How long an interrupt lets a cancelled runner finish writing before it snapshots.
_SETTLE_SECONDS = 5.0
#: How long a turn waits on a takeover before it ends and closes its browser.
TAKEOVER_SECONDS = 15 * 60


@dataclass(frozen=True)
class TurnRequest:
    thread_id: UUID
    turn_id: UUID
    message: str
    model: ModelName
    permission_mode: PermissionMode
    origin: Origin = field(default_factory=UserOrigin)
    skills: tuple[SkillName, ...] = ()
    uploads: tuple[UploadPath, ...] = ()

    def prepare(self, system_prompt: SystemPrompt) -> PreparedTurnRequest:
        return PreparedTurnRequest(
            thread_id=self.thread_id,
            turn_id=self.turn_id,
            message=self.message,
            model=self.model,
            permission_mode=self.permission_mode,
            origin=self.origin,
            skills=self.skills,
            uploads=self.uploads,
            system_prompt=system_prompt,
        )


@dataclass(frozen=True, kw_only=True)
class PreparedTurnRequest(TurnRequest):
    system_prompt: SystemPrompt


@dataclass(frozen=True)
class TurnPreparation:
    model: ModelName
    default_mode: PermissionMode
    ceiling: PermissionMode
    prompt_version: PromptVersion
    system_prompt: SystemPrompt
    profile_version: ProfileVersion | None = None
    daily_budget: DailyBudget | None = None
    budgets: Budgets = field(default_factory=Budgets)
    #: The names of the skills a turn can load.
    skills: frozenset[SkillName] = frozenset()
    #: The workspace a turn's uploads are in. None leaves a turn no upload to name.
    workspace: Path | None = None


@dataclass(frozen=True)
class TurnOutcome:
    input_tokens: int = 0
    output_tokens: int = 0
    outcome: CompletionOutcome = CompletionOutcome.WORK
    #: The price of the turn's model, None when it has none.
    price: ModelPrice | None = None
    #: Whether the built-in line intake tool completed this turn.
    intake: bool = False


@dataclass(frozen=True)
class ParkedTurn:
    pass


@dataclass(frozen=True)
class ApprovalAnswer:
    """The user's answer to an approval, and for a denial, what the model should do instead."""

    decision: ApprovalDecision
    reason: str | None = None


#: A finished takeover resumes its turn as an approved call would.
_TAKEOVER_FINISHED = ApprovalAnswer(ApprovalDecision.APPROVE)


def _no_token_usage() -> TokenTotals:
    return TokenTotals(input_tokens=0, output_tokens=0)


TurnResult = TurnOutcome | ParkedTurn
#: Prepares a turn, given the routine whose turn it is.
PrepareTurn = Callable[[RoutineName | None], TurnPreparation]
Emit = Callable[[Payload], Awaitable[Event]]


@dataclass(frozen=True)
class TurnContext:
    budgets: Budgets
    emit: Emit
    #: The body of the delivery that started the turn, handed over as the turn starts.
    delivery_body: str | None = None


class TurnRunner(Protocol):
    def routine_mode(self, name: RoutineName, /) -> PermissionMode | None: ...
    async def restore(self, thread_id: UUID, turn_id: UUID) -> PreparedTurnRequest | None: ...
    async def run(self, turn: PreparedTurnRequest, context: TurnContext, /) -> TurnResult: ...
    async def resume(
        self,
        turn: PreparedTurnRequest,
        answer: ApprovalAnswer,
        context: TurnContext,
        /,
    ) -> TurnResult: ...


class ClosedTurnHook(Protocol):
    def __call__(self, thread_id: UUID, turn_id: UUID) -> None: ...


class TitleHook(Protocol):
    def __call__(self, thread_id: UUID, turn_id: UUID, message: str) -> None: ...


@dataclass
class RunningTurn:
    request: PreparedTurnRequest
    task: asyncio.Task[None]
    interrupted: bool = False
    has_model_calls: bool = False
    usage: TokenTotals = field(default_factory=_no_token_usage)


@dataclass(frozen=True)
class TurnClaim:
    origin: Origin = field(default_factory=UserOrigin)


@dataclass(frozen=True)
class RevertibleSnapshots:
    """A recorded starting snapshot that can be restored."""

    before: TreeId


@dataclass(frozen=True)
class DiffableSnapshots:
    """Recorded starting and closing snapshots that can be compared."""

    before: TreeId
    after: TreeId


type RecordedSnapshots = RevertibleSnapshots | DiffableSnapshots


@dataclass(frozen=True)
class RevertClaim:
    """Held while a revert preview or restore accesses the shared workspace."""


class InterruptedTurnClaim:
    pass


@dataclass(frozen=True)
class CompactionClaim:
    """Held while a thread compacts on demand, so no turn starts on it meanwhile."""


type Claim = TurnClaim | InterruptedTurnClaim | RevertClaim | CompactionClaim


class Turns:
    def __init__(
        self,
        store: ThreadStore,
        log: EventLog,
        runner: TurnRunner,
        prepare_for_turn: PrepareTurn,
        permission_ceiling: Callable[[], PermissionMode],
        after_turn: ClosedTurnHook,
        snapshots: SnapshotStore | None = None,
        browser: BrowserService | None = None,
        title_later: TitleHook | None = None,
    ) -> None:
        """*browser* is the one the runner's turns use, which a turn ended on its takeover
        closes. *title_later* starts a better title for a thread its first message titled."""
        self._store = store
        self._log = log
        self._runner = runner
        self._prepare_for_turn = prepare_for_turn
        self._permission_ceiling = permission_ceiling
        self._after_turn = after_turn
        self._snapshots = snapshots
        self._browser = browser
        self._title_later = title_later
        #: The deadlines of the takeovers turns parked on, kept until each passes.
        self._deadlines: set[asyncio.Task[None]] = set()
        self._changed = asyncio.Event()
        self._running: dict[UUID, RunningTurn] = {}
        #: The thread of each interrupted turn whose task has not stopped. It can still write
        #: the workspace.
        self._stopping: dict[asyncio.Task[None], UUID] = {}
        self._claims: dict[UUID, Claim] = {}
        self._admitting = True
        self._answering = True

    def close(self) -> None:
        """Take no more turns. Accepted work, reads and approval responses keep going."""
        self._admitting = False

    def require_admitting(self) -> None:
        if not self._admitting:
            raise InstanceDraining(
                "The instance is draining. It takes no new work until it starts again."
            )

    def running(self) -> dict[UUID, Origin]:
        """What each thread is working on: a live turn, a reserved one, or a parked approval."""
        return {**self._live(), **self._parked()}

    def live_routines(self) -> dict[RoutineName, UUID]:
        """The thread of each routine's live run. None fires again until its run ends."""
        return {
            origin.name: thread
            for thread, origin in self._live().items()
            if isinstance(origin, RoutineOrigin)
        }

    def _live(self) -> dict[UUID, Origin]:
        origins = {
            thread: running.request.origin
            for thread, running in self._running.items()
            if not running.task.done()
        }
        for thread, claim in self._claims.items():
            if isinstance(claim, TurnClaim):
                origins[thread] = claim.origin
        return origins

    def _parked(self) -> dict[UUID, Origin]:
        turns = (
            self._log.turn_events(request.turn_id)
            for request in self._log.latest_in_open_turns(PARKING_EVENTS)
        )
        return {
            pending.event.thread_id: _turn_origin(events, pending.event.turn_id)
            for events in turns
            if (pending := parked_on(events)) is not None
        }

    def require_routine_idle(self, name: RoutineName, refused: str) -> None:
        """Refuse *refused*, such as a run, while the routine has a live run: a routine never
        runs twice at once."""
        thread = self.live_routines().get(name)
        if thread is not None:
            raise ThreadBusy(
                f'Routine "{name}" is already running on thread "{thread}", so this {refused} '
                "was not taken. Try again when that run finishes."
            )

    async def wait_reverted(self) -> None:
        """Wait until no revert runs."""
        while True:
            self._changed.clear()
            if not any(isinstance(claim, RevertClaim) for claim in self._claims.values()):
                return
            await self._changed.wait()

    def require_available(self) -> None:
        """Refuse a new turn while a revert runs. Turns on other threads never refuse one
        (ADR 0133)."""
        self.require_admitting()
        if any(isinstance(claim, RevertClaim) for claim in self._claims.values()):
            raise InstanceBusy("A revert is running. Wait for it to finish before starting a turn.")

    @asynccontextmanager
    async def compacting(self, thread_id: UUID) -> AsyncIterator[None]:
        """Hold the idle thread while it compacts. A draining instance compacts nothing."""
        self.require_admitting()
        self.require_thread(thread_id)
        self._require_idle(thread_id)
        claim = CompactionClaim()
        self._claims[thread_id] = claim
        try:
            yield
        finally:
            self._release_claim(thread_id, claim)

    async def wait_idle(self) -> None:
        """Wait until no live turn and no claim is left."""
        while True:
            self._changed.clear()
            if not self._live() and not self._claims:
                return
            await self._changed.wait()

    async def seal(self) -> None:
        """Wait until no live turn and no claim holds the instance, then take no more approval
        answers. A parked approval stays parked, to resume at the next start."""
        while True:
            self._changed.clear()
            if not self._live() and not self._claims:
                self._answering = False
                return
            await self._changed.wait()

    async def drain(self) -> None:
        tasks = [running.task for running in self._running.values()]
        if tasks:
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))

    async def interrupt_routines(self) -> None:
        for thread_id, running in tuple(self._running.items()):
            if not running.task.done() and isinstance(running.request.origin, RoutineOrigin):
                await self.interrupt(ThreadTurnInterruptCommand(thread_id=thread_id))

    async def interrupt_all(self) -> None:
        """Interrupt every live turn and parked approval, including one still being reserved."""
        while True:
            # Clear before reading, so a change made while interrupting is never missed.
            self._changed.clear()
            threads = tuple(self.running())
            if not threads:
                return
            interrupted = False
            for thread_id in threads:
                with suppress(CoreError):
                    await self.interrupt(ThreadTurnInterruptCommand(thread_id=thread_id))
                    interrupted = True
            if not interrupted:
                # Only a turn mid-reservation is left: it has nothing to interrupt yet.
                await self._changed.wait()

    async def set_mode(self, command: ThreadModeSetCommand) -> AcceptedResult:
        self.require_thread(command.thread_id)
        self._require_idle(command.thread_id)
        ceiling = self._permission_ceiling()
        if exceeds_ceiling(command.mode, ceiling):
            raise PermissionDenied(
                f'Permission mode "{command.mode.value}" exceeds the instance ceiling '
                f'"{ceiling.value}".'
            )
        event = await self._log.append(command.thread_id, uuid4(), ModePinned(mode=command.mode))
        return accepted(event)

    async def start(self, command: ThreadTurnStartCommand) -> AcceptedResult:
        started = await self.wake(
            command.thread_id,
            command.message,
            UserOrigin(),
            tuple(command.skills),
            tuple(command.uploads),
        )
        # A thread the user goes back to returns to the sidebar.
        self._store.unarchive(command.thread_id)
        return started

    async def diff(self, command: ThreadTurnDiffCommand) -> ThreadTurnDiffResult:
        self.require_thread(command.thread_id)
        recorded = self._recorded_snapshots(command.thread_id, command.turn_id)
        if self._snapshots is None or not isinstance(recorded, DiffableSnapshots):
            raise _snapshot_unavailable(command.turn_id)
        try:
            difference = await self._snapshots.diff(recorded.before, recorded.after)
        except SnapshotError as exc:
            raise _snapshot_unavailable(command.turn_id) from exc
        return ThreadTurnDiffResult(
            turn_id=command.turn_id,
            before=recorded.before,
            after=recorded.after,
            files=difference.files,
            patch=difference.patch,
        )

    async def preview_revert(
        self,
        command: ThreadTurnRevertPreviewCommand,
    ) -> ThreadTurnRevertPreviewResult:
        self.require_thread(command.thread_id)
        claim = await self._claim_revert(
            command.thread_id, interrupt_routines=command.interrupt_routines
        )
        try:
            recorded = self._recorded_snapshots(command.thread_id, command.turn_id)
            if self._snapshots is None or recorded is None:
                raise _snapshot_unavailable(command.turn_id)
            try:
                difference = await self._snapshots.preview_restore(recorded.before)
            except SnapshotError as exc:
                raise _snapshot_unavailable(command.turn_id) from exc
        finally:
            self._release_claim(command.thread_id, claim)
        return ThreadTurnRevertPreviewResult(
            turn_id=command.turn_id,
            files=difference.files,
        )

    async def revert(self, command: ThreadTurnRevertCommand) -> AcceptedResult:
        # A revert writes the workspace, so a draining instance takes no more of them.
        self.require_admitting()
        self.require_thread(command.thread_id)
        claim = await self._claim_revert(
            command.thread_id, interrupt_routines=command.interrupt_routines
        )
        try:
            recorded = self._recorded_snapshots(command.thread_id, command.turn_id)
            snapshots = self._snapshots
            if snapshots is None or recorded is None:
                raise _snapshot_unavailable(command.turn_id)
            revert_id = uuid4()
            try:
                previous = await snapshots.capture(
                    snapshot_ref(command.thread_id, revert_id, SnapshotBoundary.BEFORE)
                )
            except SnapshotError as exc:
                raise _snapshot_unavailable(command.turn_id) from exc
            try:
                await snapshots.restore(recorded.before)
            except SnapshotError as exc:
                logger.warning(
                    "The workspace restore failed. The pre-revert tree is %s.",
                    previous,
                    exc_info=True,
                )
                raise _snapshot_unavailable(command.turn_id) from exc
            # The work tree now holds the target's before tree, so that is what was
            # restored even when capturing the after ref fails. The revert stays
            # recorded either way, or it could not itself be reverted.
            captured = await self._capture(command.thread_id, revert_id, SnapshotBoundary.AFTER)
            restored = recorded.before if captured is None else captured
            event = await self._log.append(
                command.thread_id,
                revert_id,
                WorkspaceReverted(
                    target_turn_id=command.turn_id,
                    previous=previous,
                    restored=restored,
                ),
            )
            return accepted(event)
        finally:
            self._release_claim(command.thread_id, claim)

    async def _claim_revert(self, thread_id: UUID, *, interrupt_routines: bool) -> RevertClaim:
        """Claim the instance for a revert, first interrupting the routine runs in its way
        when *interrupt_routines* says so."""
        while True:
            # Clear before reading, so a change made while interrupting is never missed.
            self._changed.clear()
            routines = self._routines_in_revert_way()
            if not routines:
                break
            if not interrupt_routines:
                listed = ", ".join(
                    f'"{name}" on thread "{thread}"' for thread, name in routines.items()
                )
                raise RoutinesRunning(
                    f"Routine runs are in the way of the revert: {listed}. "
                    "Revert with interrupt_routines to interrupt them first."
                )
            # One at a time from a fresh read: while one interrupt settles, another routine
            # can end and a user's turn start on its thread.
            running = next(
                (
                    thread
                    for thread in routines
                    if (turn := self._running.get(thread)) is not None and not turn.task.done()
                ),
                None,
            )
            if running is None:
                # Only runs still being started are left: they have nothing to interrupt yet.
                await self._changed.wait()
            else:
                await self.interrupt(ThreadTurnInterruptCommand(thread_id=running))
        claim = RevertClaim()
        self._claims[thread_id] = claim
        return claim

    def _routines_in_revert_way(self) -> dict[UUID, RoutineName]:
        """The routine of each live routine run, by thread. Anything else in a revert's way
        refuses it, since a revert never interrupts a user's turn (ADR 0133)."""
        # The workspace is shared by every thread, so a revert under any running
        # turn would change the files out from under it. A parked routine holds only
        # its own thread (ADR 0115).
        for thread in self._stopping.values():
            raise InstanceBusy(
                f'The turn interrupted on thread "{thread}" has not stopped yet, so the revert '
                "was not taken. Revert again once it stops."
            )
        routines: dict[UUID, RoutineName] = {}
        for thread, origin in self._live().items():
            if not isinstance(origin, RoutineOrigin):
                raise _in_revert_way(thread)
            routines[thread] = origin.name
        for thread, origin in self._parked().items():
            if not isinstance(origin, RoutineOrigin):
                raise _in_revert_way(thread)
        for thread, claim in self._claims.items():
            if not isinstance(claim, TurnClaim):
                raise _in_revert_way(thread)
        return routines

    def _recorded_snapshots(self, thread_id: UUID, turn_id: UUID) -> RecordedSnapshots | None:
        """The snapshots recorded for a turn or a revert, or None if it started without one."""
        payloads = [
            event.payload
            for event in self._log.turn_events(turn_id)
            if event.thread_id == thread_id
        ]
        reverted = next(
            (payload for payload in payloads if isinstance(payload, WorkspaceReverted)),
            None,
        )
        if reverted is not None:
            return DiffableSnapshots(reverted.previous, reverted.restored)
        started = next(
            (payload for payload in payloads if isinstance(payload, TurnStarted)),
            None,
        )
        if started is None:
            raise TurnNotFound(f'Turn "{turn_id}" was not found on thread "{thread_id}".')
        closed = next((payload for payload in payloads if is_turn_closing(payload)), None)
        if closed is None:
            raise _thread_busy(thread_id)
        if started.snapshot is None:
            return None
        if closed.snapshot is None:
            return RevertibleSnapshots(started.snapshot)
        return DiffableSnapshots(started.snapshot, closed.snapshot)

    async def list_turns(self, command: ThreadTurnListCommand) -> ThreadTurnListResult:
        """Every turn on the thread, in order."""
        self.require_thread(command.thread_id)
        return ThreadTurnListResult(
            turn_ids=list(
                dict.fromkeys(
                    event.turn_id
                    for event in self._log.thread_events(command.thread_id)
                    if isinstance(event.payload, TurnStarted)
                )
            )
        )

    async def list_targets(
        self,
        command: ThreadTurnTargetListCommand,
    ) -> ThreadTurnTargetListResult:
        """Every turn target on the thread, in order, and whether each has closed."""
        self.require_thread(command.thread_id)
        closed: dict[UUID, bool] = {}
        for event in self._log.thread_events(command.thread_id):
            if isinstance(event.payload, TurnStarted):
                closed.setdefault(event.turn_id, False)
            elif isinstance(event.payload, WorkspaceReverted) or is_turn_closing(event.payload):
                closed[event.turn_id] = True
        return ThreadTurnTargetListResult(
            targets=[TurnTarget(turn_id=turn_id, closed=done) for turn_id, done in closed.items()]
        )

    async def wake(
        self,
        thread_id: UUID,
        message: str,
        origin: Origin,
        skills: tuple[SkillName, ...] = (),
        uploads: tuple[UploadPath, ...] = (),
    ) -> AcceptedResult:
        self.require_thread(thread_id)
        self.require_available()
        if not self._idle(thread_id):
            raise ThreadBusy(
                f'Thread "{thread_id}" already has a running turn, so this one was not taken. '
                "Send it again when that turn finishes."
            )
        return await self._wake(
            lambda: thread_id, message, origin, uuid4(), skills=skills, uploads=uploads
        )

    async def wake_recorded(
        self,
        thread_id: UUID,
        turn_id: UUID,
        message: str,
        origin: RoutineOrigin,
        delivery_body: str | None,
    ) -> AcceptedResult:
        self.require_thread(thread_id)
        self.require_available()
        return await self._wake(lambda: thread_id, message, origin, turn_id, delivery_body)

    async def ask(self, command: ThreadAskCommand) -> AcceptedResult:
        return await self.wake_new_thread(
            None, command.message, HomeInstanceOrigin(), tuple(command.skills)
        )

    async def wake_new_thread(
        self,
        title: str | None,
        message: str,
        origin: Origin,
        skills: tuple[SkillName, ...] = (),
    ) -> AcceptedResult:
        self.require_available()
        return await self._wake(
            lambda: self._store.create(title).id, message, origin, uuid4(), skills=skills
        )

    async def wake_claimed(
        self,
        thread_id: UUID | None,
        title: str | None,
        message: str,
        origin: Origin,
        claim: Callable[[UUID, UUID], None],
    ) -> AcceptedResult:
        """Wake the thread, unarchived, or a fresh one titled *title*, once *claim* takes the
        turn's thread and id. A turn refused before it starts leaves *claim* uncalled."""
        self.require_available()
        if thread_id is not None:
            self.require_thread(thread_id)
            self._require_idle(thread_id)
        turn_id = uuid4()

        def claimed() -> UUID:
            if thread_id is None:
                woken = self._store.create(title).id
            else:
                woken = thread_id
                self._store.unarchive(woken)
            claim(woken, turn_id)
            return woken

        return await self._wake(claimed, message, origin, turn_id)

    async def _wake(
        self,
        thread: Callable[[], UUID],
        message: str,
        origin: Origin,
        turn_id: UUID,
        delivery_body: str | None = None,
        skills: tuple[SkillName, ...] = (),
        uploads: tuple[UploadPath, ...] = (),
    ) -> AcceptedResult:
        preparation = self._prepare_for_turn(_routine(origin))
        check_daily_budget(preparation.daily_budget)
        missing = next((name for name in skills if name not in preparation.skills), None)
        if missing is not None:
            raise SkillNotFound(f'Skill "{missing}" is not available in this turn.')
        workspace = preparation.workspace
        unknown = next(
            (path for path in uploads if workspace is None or not names_upload(workspace, path)),
            None,
        )
        if unknown is not None:
            raise NotAnUpload(f'"{unknown}" is no upload in the workspace.')
        thread_id = thread()
        events = self._log.thread_events(thread_id)
        claim = TurnClaim(origin)
        self._claims[thread_id] = claim
        try:
            turn = PreparedTurnRequest(
                thread_id=thread_id,
                turn_id=turn_id,
                message=message,
                model=preparation.model,
                origin=origin,
                skills=skills,
                uploads=uploads,
                permission_mode=self._turn_mode(
                    origin,
                    _permission_mode(events, preparation.default_mode, preparation.ceiling),
                ),
                system_prompt=preparation.system_prompt,
            )
            snapshot = await self._capture(
                turn.thread_id,
                turn.turn_id,
                SnapshotBoundary.BEFORE,
            )
            started = await self._log.append(
                turn.thread_id,
                turn.turn_id,
                TurnStarted(
                    message=turn.message,
                    skills=list(turn.skills),
                    uploads=list(turn.uploads),
                    origin=turn.origin,
                    model=turn.model,
                    permission_mode=turn.permission_mode,
                    prompt_version=preparation.prompt_version,
                    profile_version=preparation.profile_version,
                    snapshot=snapshot,
                ),
            )
            if not any(isinstance(event.payload, TurnStarted) for event in events):
                self._title_untitled(thread_id, turn_id, message)
        finally:
            self._release_claim(thread_id, claim)
        self._spawn(turn, self._run(turn, preparation.budgets, delivery_body))
        return AcceptedResult(
            thread_id=turn.thread_id,
            turn_id=turn.turn_id,
            sequence=started.sequence,
        )

    async def interrupt(self, command: ThreadTurnInterruptCommand) -> AcceptedResult:
        self.require_thread(command.thread_id)
        running = self._running.get(command.thread_id)
        claim: InterruptedTurnClaim
        pending = None
        if running is not None and not running.task.done() and not running.interrupted:
            claim = InterruptedTurnClaim()
            self._claims[command.thread_id] = claim
            running.interrupted = True
            running.task.cancel()
            turn_id = running.request.turn_id
        else:
            pending = parked_on(self._log.thread_events(command.thread_id))
            if pending is None:
                raise _no_active_turn(command.thread_id)
            turn_id = pending.event.turn_id
            if isinstance(self._claims.get(command.thread_id), InterruptedTurnClaim):
                raise _no_active_turn(command.thread_id)
            claim = InterruptedTurnClaim()
            self._claims[command.thread_id] = claim

        try:
            if running is not None:
                # The workspace only stops changing once the cancelled task is done,
                # but ADR 0008 keeps an interrupt from waiting on a runner that
                # suppresses cancellation, so the snapshot gives up its accuracy
                # rather than the command's return.
                await asyncio.wait((running.task,), timeout=_SETTLE_SECONDS)
            usage = (
                running.usage
                if running is not None
                else _recorded_model_usage(self._log.turn_events(turn_id))
            )
            interrupted = await self._log.append(
                command.thread_id,
                turn_id,
                TurnInterrupted(
                    snapshot=await self._capture(
                        command.thread_id,
                        turn_id,
                        SnapshotBoundary.AFTER,
                    ),
                    **usage.model_dump(),
                ),
            )
            self._schedule_after_turn(command.thread_id, turn_id)
        finally:
            self._release_claim(command.thread_id, claim)
        if running is not None and self._running.get(command.thread_id) is running:
            del self._running[command.thread_id]
            if not running.task.done():
                self._stopping[running.task] = command.thread_id
        if pending is not None and self._browser is not None:
            await self._browser.close(turn_id)
        return accepted(interrupted)

    async def respond(self, command: ThreadApprovalRespondCommand) -> AcceptedResult:
        self.require_thread(command.thread_id)
        if not self._answering:
            raise InstanceDraining(
                "The instance has drained. The approval waits for its next start."
            )
        events = self._log.thread_events(command.thread_id)
        pending = pending_approval(events)
        known = any(
            isinstance(event.payload, ApprovalRequested)
            and event.payload.approval_id == command.approval_id
            for event in events
        )
        if pending is None and known:
            raise _no_active_turn(command.thread_id)
        if pending is None or pending.request.approval_id != command.approval_id:
            raise ApprovalNotFound(f'Approval "{command.approval_id}" was not found.')
        running = self._running.get(command.thread_id)
        if command.thread_id in self._claims or (running is not None and not running.task.done()):
            raise _thread_busy(command.thread_id)
        origin = _turn_origin(events, pending.event.turn_id)
        if command.decision is ApprovalDecision.ALLOW_IN_ROUTINE and not isinstance(
            origin, RoutineOrigin
        ):
            raise GrantOutsideRoutine(
                "Only an approval raised in a routine's turn can allow its tool in the routine."
            )
        if (
            command.decision is ApprovalDecision.MARK_READ_ONLY
            and pending.request.rule != AUTHORED_RULE
        ):
            raise ReadOnlyMarkRefused("Only an authored tool's approval marks it read-only.")
        return await self._resume_parked(
            pending.event, origin, ApprovalAnswer(command.decision, command.reason)
        )

    async def resume_takeover(self, command: ThreadTakeoverResumeCommand) -> AcceptedResult:
        """Resume the turn parked on the takeover the user finished, with its page as they left
        it on the hub."""
        if not self._answering:
            raise InstanceDraining(
                "The instance has drained. The takeover waits for its next start."
            )
        self.require_thread(command.thread_id)
        events = self._log.thread_events(command.thread_id)
        pending = pending_takeover(events)
        if pending is None or pending.request.takeover_id != command.takeover_id:
            raise TakeoverNotFound(f'Takeover "{command.takeover_id}" was not found.')
        running = self._running.get(command.thread_id)
        if command.thread_id in self._claims or (running is not None and not running.task.done()):
            raise _thread_busy(command.thread_id)
        origin = _turn_origin(events, pending.event.turn_id)
        return await self._resume_parked(pending.event, origin, _TAKEOVER_FINISHED)

    def _abandon_later(self, takeover: PendingTakeover) -> None:
        task = asyncio.create_task(self._abandon(takeover))
        self._deadlines.add(task)
        task.add_done_callback(self._deadlines.discard)

    async def _abandon(self, takeover: PendingTakeover) -> None:
        """End the turn and close its browser, unless the user finished the takeover in time."""
        await asyncio.sleep(TAKEOVER_SECONDS)
        thread_id, turn_id = takeover.event.thread_id, takeover.event.turn_id
        pending = pending_takeover(self._log.turn_events(turn_id))
        if pending != takeover or thread_id in self._claims:
            return
        claim = InterruptedTurnClaim()
        self._claims[thread_id] = claim
        try:
            await self._log.append(
                thread_id,
                turn_id,
                TurnFailed(
                    code=ErrorCode.TAKEOVER_ABANDONED,
                    message=(
                        f"Nobody finished the takeover within {TAKEOVER_SECONDS / 60:g} "
                        "minutes, so the turn ended."
                    ),
                    snapshot=await self._capture(thread_id, turn_id, SnapshotBoundary.AFTER),
                    **_recorded_model_usage(self._log.turn_events(turn_id)).model_dump(),
                ),
            )
            self._schedule_after_turn(thread_id, turn_id)
        finally:
            self._release_claim(thread_id, claim)
        if self._browser is not None:
            await self._browser.close(turn_id)

    async def _resume_parked(
        self, parked: Event, origin: Origin, answer: ApprovalAnswer
    ) -> AcceptedResult:
        """Resume the turn parked at *parked* with *answer*."""
        if isinstance(origin, RoutineOrigin):
            # A parked routine let a revert and its routine's next run in, so it starts again
            # like a new turn.
            self.require_available()
            self.require_routine_idle(origin.name, "answer")
        # The parked turn itself owns the instance reservation.
        claim = TurnClaim(origin)
        self._claims[parked.thread_id] = claim
        try:
            preparation = self._prepare_for_turn(_routine(origin))
            turn = await self._runner.restore(parked.thread_id, parked.turn_id)
            if self._claims.get(parked.thread_id) is not claim:
                raise _no_active_turn(parked.thread_id)
            if turn is None:
                raise InvalidParkedTurn("The parked turn cannot resume after a runtime restart.")
            turn = replace(
                turn,
                permission_mode=self._turn_mode(
                    turn.origin,
                    constrain_mode(turn.permission_mode, preparation.ceiling),
                ),
            )
            self._spawn(turn, self._resume(turn, answer, preparation.budgets))
        finally:
            self._release_claim(parked.thread_id, claim)
        # A resume appends no event, so the event it parked at is the resume cursor.
        return AcceptedResult(
            thread_id=turn.thread_id,
            turn_id=turn.turn_id,
            sequence=parked.sequence,
        )

    def _turn_mode(self, origin: Origin, mode: PermissionMode) -> PermissionMode:
        """The routine's mode for a routine turn, or *mode* for other turns and missing routines."""
        if isinstance(origin, RoutineOrigin):
            return self._runner.routine_mode(origin.name) or mode
        return mode

    def _title_untitled(self, thread_id: UUID, turn_id: UUID, message: str) -> None:
        thread = self._store.thread(thread_id)
        title = first_message_title(message)
        if thread is not None and thread.title is None and title:
            self._store.rename(thread_id, title)
            if self._title_later is not None:
                self._title_later(thread_id, turn_id, message)

    def require_thread(self, thread_id: UUID) -> None:
        if not self._store.exists(thread_id):
            raise ThreadNotFound(f'Thread "{thread_id}" was not found.')

    def _require_idle(self, thread_id: UUID) -> None:
        if not self._idle(thread_id):
            raise _thread_busy(thread_id)

    def busy_threads(self) -> set[UUID]:
        """Each thread a turn runs, waits or is being started on, or that something else, such
        as a compaction, holds."""
        return {*self._claims, *self._live(), *self._parked()}

    def _idle(self, thread_id: UUID) -> bool:
        return thread_id not in self.busy_threads()

    def _release_claim(
        self,
        thread_id: UUID,
        claim: Claim,
    ) -> None:
        if self._claims.get(thread_id) is claim:
            del self._claims[thread_id]
        self._changed.set()

    def _spawn(self, turn: PreparedTurnRequest, work: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(work)
        model_calls = _recorded_model_calls(self._log.turn_events(turn.turn_id))
        self._running[turn.thread_id] = RunningTurn(
            turn,
            task,
            has_model_calls=bool(model_calls),
            usage=_sum_model_calls(model_calls),
        )
        task.add_done_callback(partial(self._forget_task, turn.thread_id))

    def _owned_running_turn(self, turn: PreparedTurnRequest) -> RunningTurn | None:
        running = self._running.get(turn.thread_id)
        if running is None or running.request.turn_id != turn.turn_id or running.interrupted:
            return None
        return running

    async def _run(
        self, turn: PreparedTurnRequest, budgets: Budgets, delivery_body: str | None
    ) -> None:
        await self._finish(
            turn,
            budgets,
            lambda context: self._runner.run(turn, replace(context, delivery_body=delivery_body)),
        )

    async def _resume(
        self,
        turn: PreparedTurnRequest,
        answer: ApprovalAnswer,
        budgets: Budgets,
    ) -> None:
        await self._finish(
            turn,
            budgets,
            lambda context: self._runner.resume(turn, answer, context),
        )

    async def _finish(
        self,
        turn: PreparedTurnRequest,
        budgets: Budgets,
        run: Callable[[TurnContext], Awaitable[TurnResult]],
    ) -> None:
        closed = False

        async def emit(payload: Payload) -> Event:
            nonlocal closed
            # A tool can keep its context, and report through it, after the turn has closed.
            if closed:
                raise _no_active_turn(turn.thread_id)
            running = self._owned_running_turn(turn)
            if running is None:
                # interrupt appends turn.interrupted outside this closure.
                closed = any(
                    is_turn_closing(event.payload) for event in self._log.turn_events(turn.turn_id)
                )
                if closed:
                    raise _no_active_turn(turn.thread_id)
                raise TurnInterruptedError
            event = await self._log.append(turn.thread_id, turn.turn_id, payload)
            closed = is_turn_closing(payload)
            if isinstance(payload, ModelCompleted):
                running.has_model_calls = True
                running.usage = _sum_model_calls((running.usage, payload))
            return event

        try:
            outcome = await run(TurnContext(budgets, emit))
        except CoreError as exc:
            code = exc.code
            message = str(exc)
        except Exception:
            logger.exception("The model turn failed.")
            code = ErrorCode.INTERNAL
            message = "The model turn failed unexpectedly."
        else:
            if isinstance(outcome, ParkedTurn):
                if (takeover := pending_takeover(self._log.turn_events(turn.turn_id))) is not None:
                    self._abandon_later(takeover)
                return
            running = self._owned_running_turn(turn)
            if running is None:
                return
            if outcome.outcome is CompletionOutcome.NO_WORK:
                usage = _no_token_usage()
            elif running.has_model_calls:
                usage = running.usage
            else:
                usage = TokenTotals(
                    input_tokens=outcome.input_tokens,
                    output_tokens=outcome.output_tokens,
                )
            await emit(
                TurnCompleted(
                    outcome=outcome.outcome,
                    intake=outcome.intake,
                    snapshot=await self._capture(
                        turn.thread_id,
                        turn.turn_id,
                        SnapshotBoundary.AFTER,
                    ),
                    cost=None if outcome.price is None else token_cost(usage, outcome.price),
                    **usage.model_dump(),
                )
            )
            self._schedule_after_turn(turn.thread_id, turn.turn_id)
            return

        running = self._owned_running_turn(turn)
        if running is None:
            return
        usage = running.usage
        await emit(
            TurnFailed(
                code=code,
                message=message,
                snapshot=await self._capture(
                    turn.thread_id,
                    turn.turn_id,
                    SnapshotBoundary.AFTER,
                ),
                **usage.model_dump(),
            )
        )
        self._schedule_after_turn(turn.thread_id, turn.turn_id)

    async def _capture(
        self,
        thread_id: UUID,
        turn_id: UUID,
        boundary: SnapshotBoundary,
    ) -> TreeId | None:
        """Snapshot the workspace, or record nothing when the snapshot cannot be taken."""
        if self._snapshots is None:
            return None
        try:
            return await self._snapshots.capture(snapshot_ref(thread_id, turn_id, boundary))
        except SnapshotError:
            logger.warning("The workspace snapshot could not be taken.", exc_info=True)
            return None

    def _schedule_after_turn(self, thread_id: UUID, turn_id: UUID) -> None:
        try:
            self._after_turn(thread_id, turn_id)
        except Exception:
            logger.exception("The turn recap could not be scheduled.")

    def _forget_task(self, thread_id: UUID, task: asyncio.Task[None]) -> None:
        self._changed.set()
        self._stopping.pop(task, None)
        running = self._running.get(thread_id)
        if running is not None and running.task is task:
            del self._running[thread_id]
        if not task.cancelled() and (exception := task.exception()) is not None:
            task.get_loop().call_exception_handler(
                {
                    "message": "A turn task failed outside the event stream.",
                    "exception": exception,
                    "task": task,
                }
            )


def _turn_origin(events: Sequence[Event], turn_id: UUID) -> Origin:
    return next(
        event.payload.origin
        for event in events
        if event.turn_id == turn_id and isinstance(event.payload, TurnStarted)
    )


def _sum_model_calls(calls: Sequence[TokenTotals]) -> TokenTotals:
    return TokenTotals(
        input_tokens=sum(call.input_tokens for call in calls),
        output_tokens=sum(call.output_tokens for call in calls),
        cache_read_tokens=sum(call.cache_read_tokens for call in calls),
        cache_creation_tokens=sum(call.cache_creation_tokens for call in calls),
    )


def _recorded_model_calls(turn_events: Sequence[Event]) -> list[ModelCompleted]:
    return [event.payload for event in turn_events if isinstance(event.payload, ModelCompleted)]


def _recorded_model_usage(turn_events: Sequence[Event]) -> TokenTotals:
    return _sum_model_calls(_recorded_model_calls(turn_events))


def _routine(origin: Origin) -> RoutineName | None:
    return origin.name if isinstance(origin, RoutineOrigin) else None


def _permission_mode(
    events: Sequence[Event],
    default: PermissionMode,
    ceiling: PermissionMode,
) -> PermissionMode:
    return constrain_mode(pinned_mode(events) or default, ceiling)


def _thread_busy(thread_id: UUID) -> ThreadBusy:
    return ThreadBusy(f'Thread "{thread_id}" already has a running turn.')


def _in_revert_way(thread_id: UUID) -> InstanceBusy:
    return InstanceBusy(
        f'Thread "{thread_id}" has a turn running or waiting, so the revert was not taken. '
        "Wait for it to finish before reverting."
    )


def _snapshot_unavailable(turn_id: UUID) -> SnapshotUnavailable:
    return SnapshotUnavailable(f'Workspace snapshots are unavailable for turn "{turn_id}".')


def _no_active_turn(thread_id: UUID) -> NoActiveTurn:
    return NoActiveTurn(f'Thread "{thread_id}" has no active turn.')
