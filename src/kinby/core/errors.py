"""Errors raised by the core package."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from kinby.contracts import ErrorCode, ErrorEnvelope, ToolResult

if TYPE_CHECKING:
    from kinby.core.turn_metrics import UnpricedModel

BudgetName = Literal["steps", "tokens", "seconds", "usd_per_day"]
#: How many of a turn's tool results a context overflow names.
_LARGEST_RESULTS = 3


class CoreError(Exception):
    code: ErrorCode = ErrorCode.INTERNAL
    retryable: bool = False

    def envelope(self) -> ErrorEnvelope:
        """How a client hears about this error."""
        return ErrorEnvelope(code=self.code, message=str(self), retryable=self.retryable)


class CodeStepFailed(CoreError):
    """A routine code step could not finish."""


class CodeStepNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class RoutineNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class RoutinePending(CoreError):
    """Deliveries wait on the routine, so deleting or renaming it would drop them."""

    code = ErrorCode.ROUTINE_PENDING


class RoutineRefused(CoreError):
    """The routine loader refused the routine, so nothing was written."""

    code = ErrorCode.INVALID_ARGUMENT


class ReminderNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class ReminderRefused(CoreError):
    """The reminder's time is not one it can come due at, or it is no longer pending."""

    code = ErrorCode.INVALID_ARGUMENT


class SkillNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class McpServerNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class StaleWrite(CoreError):
    """The file changed since the client read it, so the write would overwrite a change unseen."""

    code = ErrorCode.STALE


class FactoryNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class FactoryVersionNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class FactoryInUse(CoreError):
    """Lines or instances depend on the factory, so it stays."""

    code = ErrorCode.INVALID_ARGUMENT


class FactoryCheckFailed(CoreError):
    """An edit failed the factory check, so the hub kept the factory it had."""

    code = ErrorCode.INVALID_ARGUMENT

    def __init__(
        self, problems: tuple[str, ...], needing_off: dict[str, str] | None = None
    ) -> None:
        super().__init__(
            "The factory check failed, so nothing changed:\n"
            + "\n".join(f"- {problem}" for problem in problems)
        )
        self.problems = problems
        #: What each step that's on needs of an off step, by the step's id, for a step turned off
        #: or on.
        self.needing_off = needing_off or {}

    def envelope(self) -> ErrorEnvelope:
        return ErrorEnvelope(
            code=self.code, message=str(self), retryable=self.retryable, fields=self.needing_off
        )


class NameTaken(CoreError):
    """An instance the hub lists has this name already, so another may not take it."""

    code = ErrorCode.INVALID_ARGUMENT


class HomeInstanceKept(CoreError):
    """The home instance is never removed."""

    code = ErrorCode.INVALID_ARGUMENT


class FactoryRunNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class RunNeedsNoHuman(CoreError):
    """The factory run has not stopped for the user, so the hub moves it on its own."""

    code = ErrorCode.INVALID_ARGUMENT


class RunAwaitsNoApproval(CoreError):
    """Only a run parked at an approve step is approved."""

    code = ErrorCode.INVALID_ARGUMENT


class RunAwaitsNoAnswer(CoreError):
    """Only the ask a run's kinby turn is parked on is answered."""

    code = ErrorCode.INVALID_ARGUMENT


class NotAnEarlierStep(CoreError):
    """A run is only ever sent back to a step before the one it stopped at."""

    code = ErrorCode.INVALID_ARGUMENT


class RunCannotFinish(CoreError):
    """A run with no step left to take ends done only once it holds each done_requires value."""

    code = ErrorCode.INVALID_ARGUMENT


class NotAnIntake(CoreError):
    """No line names this instance and routine as its intake, so no run started."""

    code = ErrorCode.PERMISSION_DENIED


class NotAnUpload(CoreError):
    """A turn named a path that is no file under the workspace's uploads, so it did not start, or
    a read named one outside them."""

    code = ErrorCode.INVALID_ARGUMENT


class UploadNotFound(CoreError):
    """The upload a read named is no longer in the workspace."""

    code = ErrorCode.NOT_FOUND


class IntakeFailed(CoreError):
    """A line's intake tool did not run on its workbench, or failed there, so it handed the line
    no work item."""


class WorkspaceReadFailed(CoreError):
    """A read of a workbench's workspace did not reach the workbench, or found nothing to read."""


class WorkspaceReadRefused(WorkspaceReadFailed):
    """A read of a workbench's workspace named a path outside it, or a command that is no shell
    read."""

    code = ErrorCode.PERMISSION_DENIED


class ThreadNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class ViewNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class AuthoredToolNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class MemoryNodeNotFound(CoreError):
    """No live knowledge graph node has this id: none was written, or it was forgotten."""

    code = ErrorCode.NOT_FOUND


class InvalidMemoryNode(CoreError):
    """The id cannot name a knowledge graph node, such as one with a path in it."""

    code = ErrorCode.INVALID_ARGUMENT


class EpisodeUnchangeable(CoreError):
    """An episode records what happened in a turn, so it can be forgotten but not corrected or
    marked standing."""

    code = ErrorCode.INVALID_ARGUMENT


class InstanceBusy(CoreError):
    code = ErrorCode.INSTANCE_BUSY
    retryable = True


class RoutinesRunning(CoreError):
    """Only routine runs are in a workspace revert's way."""

    code = ErrorCode.ROUTINES_RUNNING


class InstanceDraining(CoreError):
    """The instance is finishing its accepted work and takes no new work."""

    code = ErrorCode.INSTANCE_DRAINING


class ManagedInstanceNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class WorkbenchNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class LineNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class LineBusy(CoreError):
    """A run of the line is running a step, so the line keeps its owner."""

    code = ErrorCode.INVALID_ARGUMENT


class WorkbenchInUse(CoreError):
    """A line on the workbench has unfinished runs, so the workbench stays."""

    code = ErrorCode.INVALID_ARGUMENT


class InstanceUnavailable(CoreError):
    """The hub cannot reach the instance: it is not running, or did not answer."""

    retryable = True


class McpRegistryUnreachable(CoreError):
    """The MCP Registry did not answer a search, or answered it with an error."""

    retryable = True


class McpSignInFailed(CoreError):
    """An MCP sign-in did not start or did not finish. The message says why, for the user."""

    code = ErrorCode.INVALID_ARGUMENT


class McpSignInPending(CoreError):
    """The instance holds no MCP sign-in to the server that the server accepts."""

    code = ErrorCode.MCP_SIGN_IN_PENDING


class McpSignInUnreachable(CoreError):
    """The hub could not reach the authorization server to renew an MCP sign-in."""

    retryable = True


class InstanceAnswerLost(InstanceUnavailable):
    """The instance took the hub's call and its answer never came, so it may have acted."""


class InstanceRefused(CoreError):
    """The instance answered a call the hub made for another with an error, which that caller
    hears as the instance said it."""

    def __init__(self, error: ErrorEnvelope) -> None:
        super().__init__(error.message)
        self.error = error

    def envelope(self) -> ErrorEnvelope:
        return self.error


class HubSecretNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class ChannelNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class ChannelUnpaired(CoreError):
    """The channel waits for its pairing code, so it sends nothing yet."""

    code = ErrorCode.INVALID_ARGUMENT


class NotificationNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class OptionNotOffered(CoreError):
    """A reply named an option its notification does not offer."""

    code = ErrorCode.INVALID_ARGUMENT


class NotificationCapReached(CoreError):
    """The instance raised its daily cap of notifications, so the hub takes no more today."""

    code = ErrorCode.RESOURCE_EXHAUSTED


class AdoptionBlocked(CoreError):
    """The adoption preflight found something the operator has to settle first."""

    code = ErrorCode.INVALID_ARGUMENT


class ImageNotPrepared(CoreError):
    """No image preparation stored what the image declares, and describing never builds."""

    code = ErrorCode.NOT_PREPARED


class InvalidValues(CoreError):
    """Some values the client sent are invalid. The envelope names what is wrong with each."""

    message = "Some values are invalid."

    def __init__(self, fields: dict[str, str]) -> None:
        super().__init__(self.message)
        self.fields = fields

    def envelope(self) -> ErrorEnvelope:
        return ErrorEnvelope(
            code=self.code, message=str(self), retryable=self.retryable, fields=self.fields
        )


class InvalidSetup(InvalidValues):
    """Some setup values are missing or invalid, so nothing was created."""

    code = ErrorCode.INVALID_SETUP
    message = "Some setup values are missing or invalid."


class InvalidConfig(InvalidValues):
    """Some config values are invalid, so the file was left alone."""

    code = ErrorCode.INVALID_ARGUMENT


class InvalidFact(InvalidValues):
    """Some of a fact's values are invalid, so nothing was written."""

    code = ErrorCode.INVALID_ARGUMENT


class InvalidWorkItem(InvalidValues):
    """The work item does not carry the values its factory declares, so no run started."""

    code = ErrorCode.INVALID_ARGUMENT
    message = "The work item does not match what the factory declares."


class LifecycleOperationNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class LoginNotFound(CoreError):
    """The instance's template declares no subscription login by this id."""

    code = ErrorCode.NOT_FOUND


class LifecycleOperationInFlight(CoreError):
    """Another lifecycle operation owns this managed instance right now."""

    code = ErrorCode.INSTANCE_BUSY
    retryable = True


class ThreadBusy(CoreError):
    code = ErrorCode.THREAD_BUSY
    retryable = True


class TurnOpen(CoreError):
    code = ErrorCode.TURN_OPEN


class NothingToCompact(CoreError):
    """Every turn since the thread's last compaction fits in what a compaction keeps."""

    code = ErrorCode.INVALID_ARGUMENT


class TurnNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class SnapshotUnavailable(CoreError):
    code = ErrorCode.SNAPSHOT_UNAVAILABLE


class PermissionDenied(CoreError):
    code = ErrorCode.PERMISSION_DENIED


class BudgetExceeded(CoreError):
    code = ErrorCode.BUDGET_EXCEEDED

    def __init__(self, budget: BudgetName, value: int | float) -> None:
        if budget == "usd_per_day":
            amount = format(Decimal(str(value)), "f")
            super().__init__(f"The daily cost reached the usd_per_day budget of {amount}.")
            return
        super().__init__(f"The turn exceeded the {budget} budget of {value}.")


class ModelUnpriced(CoreError):
    code = ErrorCode.MODEL_UNPRICED

    def __init__(self, model: UnpricedModel) -> None:
        super().__init__(f'Model "{model}" has no price. Add [prices."{model}"] to kinby.toml.')


class ContextOverflow(CoreError):
    """The provider refused a model call because the prompt was too long for the model."""

    code = ErrorCode.CONTEXT_OVERFLOW

    def __init__(self, results: Sequence[ToolResult]) -> None:
        largest = sorted(results, key=_whole_size, reverse=True)[:_LARGEST_RESULTS]
        named = ", ".join(
            f"{result.name} ({_whole_size(result):,} characters)" for result in largest
        )
        super().__init__(
            "The prompt grew too long for the model."
            + (f" The turn's largest tool results: {named}." if named else "")
            + " Narrow the call, such as with a filter or a limit, before trying it again."
        )


def _whole_size(result: ToolResult) -> int:
    return len(result.output) if result.size is None else result.size


class NoActiveTurn(CoreError):
    code = ErrorCode.NO_ACTIVE_TURN


class ModelNoResponse(CoreError):
    pass


class InvalidApprovalRequest(CoreError):
    """The turn runner produced an approval request with the wrong type."""


class TurnInterruptedError(asyncio.CancelledError):
    """Stop work that tries to emit after its turn was interrupted."""


class ApprovalNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class TakeoverNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class BrowserProfileNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class BrowserProfileNameTaken(CoreError):
    code = ErrorCode.INVALID_ARGUMENT


class BrowserProfileNotSaved(CoreError):
    """The browser the user signed in on stays open, so saving it again can succeed."""

    retryable = True


class BrowserNotOpen(CoreError):
    """The instance's turn has no browser open on the hub."""

    code = ErrorCode.NOT_FOUND


class VaultEntryNotFound(CoreError):
    code = ErrorCode.NOT_FOUND


class VaultEntryInvalid(CoreError):
    code = ErrorCode.INVALID_ARGUMENT


class VaultFillRefused(CoreError):
    """A page off the entry's site, or a field the entry has no value for."""

    code = ErrorCode.PERMISSION_DENIED


class BrowserActionFailed(CoreError):
    """The turn's page refused what the turn asked of it, such as a click on a covered element,
    or the browser failed at it."""

    code = ErrorCode.INVALID_ARGUMENT


class GrantOutsideRoutine(CoreError):
    """Only an approval raised in a routine's turn allows its tool in the routine (ADR 0112)."""

    code = ErrorCode.INVALID_ARGUMENT


class CodeStepGrantRefused(CoreError):
    """A routine's page grants the routine only its own code step (ADR 0119)."""

    code = ErrorCode.INVALID_ARGUMENT


class ReadOnlyMarkRefused(CoreError):
    """Only an approval for an authored tool's call marks the tool read-only (ADR 0109)."""

    code = ErrorCode.INVALID_ARGUMENT


class InvalidParkedTurn(CoreError):
    """The live runner state for a parked turn is unavailable."""

    code = ErrorCode.PARKED_TURN_UNAVAILABLE
