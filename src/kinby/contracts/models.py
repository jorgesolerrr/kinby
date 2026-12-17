"""Keep validation rules identical on both sides of the dispatcher boundary."""

from __future__ import annotations

import ast
import inspect
import re
import textwrap
from copy import copy
from datetime import date, datetime
from enum import StrEnum
from itertools import takewhile
from pathlib import Path
from typing import Annotated, Literal, NewType, Self, TypeIs
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Base64Bytes,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    StringConstraints,
    field_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic.fields import FieldInfo

NodeId = NewType("NodeId", str)
GateRule = NewType("GateRule", str)


class ContractModel(BaseModel):
    """Reject unknown input before a handler can mistake it for valid data."""

    model_config = ConfigDict(extra="forbid")


def described_fields(model: type[ContractModel]) -> dict[str, FieldInfo]:
    """*model*'s fields, each described by the ``#:`` comment above it in its class's source."""
    comments: dict[str, str] = {}
    for each in reversed(model.__mro__[: model.__mro__.index(BaseModel)]):
        comments |= _field_comments(each)
    # A model naming a type defined below it holds that annotation unresolved until it completes.
    model.model_rebuild()
    described = {}
    for name, field in model.model_fields.items():
        described[name] = copy(field)
        described[name].description = field.description or comments.get(name)
    return described


def _field_comments(model: type) -> dict[str, str]:
    source = inspect.getsource(model)
    lines = source.splitlines()
    comments = {}
    for node in ast.iter_child_nodes(ast.parse(textwrap.dedent(source)).body[0]):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            above = (line.strip() for line in reversed(lines[: node.lineno - 1]))
            comment = [
                line.removeprefix("#:").strip()
                for line in takewhile(lambda line: line.startswith("#:"), above)
            ]
            if comment:
                comments[node.target.id] = " ".join(reversed(comment))
    return comments


class Scope(StrEnum):
    THREAD_READ = "thread:read"
    THREAD_OPERATE = "thread:operate"
    THREAD_ADMIN = "thread:admin"
    THREAD_RATE = "thread:rate"
    INSTANCE_READ = "instance:read"
    INSTANCE_ADMIN = "instance:admin"
    INSTANCE_LIFECYCLE = "instance:lifecycle"
    HUB_READ = "hub:read"
    HUB_ADMIN = "hub:admin"
    HUB_UPDATE = "hub:update"
    #: Run the intake of a line the instance owns. Every instance holds it, on its hub route.
    LINE_INTAKE = "line:intake"
    #: Hand work to the lines the instance owns and list them, read their workbenches, and record
    #: those workbenches' repository commands. Every instance holds it, on its hub route.
    LINE_OWNER = "line:owner"
    #: Read another instance through the hub, and run the hub writes the user approved. Only the
    #: home instance holds it, on its hub route.
    HUB_HOME = "hub:home"
    #: Raise a notification for the hub to send through its channels. Every instance holds it, on
    #: its hub route.
    NOTIFICATION_RAISE = "notification:raise"
    #: Open the hub's browser for one turn, act on its page and read it, fill a sign-in from the
    #: instance's vault, and list and save its browser profiles and list its vault entries. Only
    #: a browser-on instance holds it, on its hub route (ADR 0114).
    BROWSER_OPEN = "browser:open"
    #: Get the hub's route to one of the instance's remote MCP servers, which carries its calls
    #: with the credentials the hub holds. Every instance holds it, on its hub route (ADR 0139).
    MCP_ROUTE = "mcp:route"
    #: Search and open, read-only, the memory of the owner of a line the workbench carries, for
    #: one of that line's runs. Every workbench holds it, on its hub route (ADR 0134).
    WORKBENCH_MEMORY = "workbench:memory"


#: What a client driving one instance holds. Lifecycle is granted by the control route alone.
INSTANCE_SCOPES = frozenset(
    {
        Scope.THREAD_READ,
        Scope.THREAD_OPERATE,
        Scope.THREAD_ADMIN,
        Scope.THREAD_RATE,
        Scope.INSTANCE_READ,
        Scope.INSTANCE_ADMIN,
    }
)
CONTROL_SCOPES = INSTANCE_SCOPES | {Scope.INSTANCE_LIFECYCLE}

#: What the home instance holds on its hub route: the hub's reads, and the reads of an instance
#: the hub relays to it.
HOME_SCOPES = frozenset({Scope.HUB_READ, Scope.HUB_HOME})
#: What every instance holds on its hub route (ADR 0103).
NOTIFICATION_SCOPES = frozenset({Scope.NOTIFICATION_RAISE})
#: What every instance holds on its hub route, since any instance can own a line (ADR 0125).
LINE_SCOPES = frozenset({Scope.LINE_INTAKE, Scope.LINE_OWNER})
#: What an instance whose manifest turns the browser on holds on its hub route (ADR 0113).
BROWSER_SCOPES = frozenset({Scope.BROWSER_OPEN})
#: What every instance holds on its hub route, for its remote MCP servers (ADR 0139).
MCP_ROUTE_SCOPES = frozenset({Scope.MCP_ROUTE})
#: What every workbench holds on its hub route, for its runs' agent steps (ADR 0134).
WORKBENCH_MEMORY_SCOPES = frozenset({Scope.WORKBENCH_MEMORY})
#: What a client authenticated against the hub holds: a hub has one user.
HUB_SCOPES = (
    frozenset(Scope)
    - NOTIFICATION_SCOPES
    - BROWSER_SCOPES
    - MCP_ROUTE_SCOPES
    - WORKBENCH_MEMORY_SCOPES
    - {Scope.HUB_HOME}
)
#: What the update token holds: run an instance update and follow its operation.
UPDATE_SCOPES = frozenset({Scope.HUB_UPDATE})

#: The secret a hub presents to one instance's contract server.
ControlToken = NewType("ControlToken", str)
#: Where an instance or a workbench finds its control token.
CONTROL_TOKEN_VARIABLE = "KINBY_CONTROL_TOKEN"

#: The single secret the user presents to the hub's contract server.
AccessToken = NewType("AccessToken", str)

#: The secret CI presents to the hub's contract server. It holds the update scopes only.
UpdateToken = NewType("UpdateToken", str)


class ErrorCode(StrEnum):
    NOT_FOUND = "NOT_FOUND"
    THREAD_BUSY = "THREAD_BUSY"
    INSTANCE_BUSY = "INSTANCE_BUSY"
    #: Only routine runs are in a workspace revert's way. The same revert with
    #: interrupt_routines interrupts them first.
    ROUTINES_RUNNING = "ROUTINES_RUNNING"
    INSTANCE_DRAINING = "INSTANCE_DRAINING"
    TURN_OPEN = "TURN_OPEN"
    NO_ACTIVE_TURN = "NO_ACTIVE_TURN"
    PARKED_TURN_UNAVAILABLE = "PARKED_TURN_UNAVAILABLE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    MODEL_UNPRICED = "MODEL_UNPRICED"
    SNAPSHOT_UNAVAILABLE = "SNAPSHOT_UNAVAILABLE"
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    #: No image preparation stored a descriptor for this selection yet.
    NOT_PREPARED = "NOT_PREPARED"
    #: Some setup values are missing or invalid. The envelope names each field.
    INVALID_SETUP = "INVALID_SETUP"
    #: The file changed since the client read it, so the write was refused. Read it again.
    STALE = "STALE"
    #: The routine has deliveries waiting to fire, so it cannot be deleted yet.
    ROUTINE_PENDING = "ROUTINE_PENDING"
    #: Nobody finished the takeover the turn waited on before its deadline, so the turn ended.
    TAKEOVER_ABANDONED = "TAKEOVER_ABANDONED"
    #: The provider refused a model call because the prompt was too long. The message names the
    #: turn's largest tool results.
    CONTEXT_OVERFLOW = "CONTEXT_OVERFLOW"
    #: The MCP sign-in is pending: never done, signed out, or one the server stopped accepting.
    #: The user signs in again from the web app.
    MCP_SIGN_IN_PENDING = "MCP_SIGN_IN_PENDING"
    #: Raised by a client, never sent by a server: its connection dropped under a call,
    #: or never came up.
    CONNECTION_LOST = "CONNECTION_LOST"
    INTERNAL = "INTERNAL"


class ErrorEnvelope(ContractModel):
    code: ErrorCode
    message: str
    retryable: bool
    #: What is wrong with each value the client sent, by field name. INVALID_SETUP fills it, and
    #: so does INVALID_ARGUMENT for a config write, and for a payload the contract refuses, by the
    #: dotted path of the value, such as ``server.entry.stdio.command``. A factory check that
    #: refused turning a step off or on fills it with what each step that's on needs of an off
    #: step, by the step's id.
    fields: dict[str, str] = Field(default_factory=dict)

    @property
    def explained(self) -> str:
        """The message, then what is wrong with each field, for a client that prints the error."""
        if not self.fields:
            return self.message
        return f"{self.message} {'; '.join(f'{name}: {why}' for name, why in self.fields.items())}"


class PermissionMode(StrEnum):
    READ_ONLY = "read-only"
    ASK = "ask"
    AUTO = "auto"
    FULL_ACCESS = "full-access"


class GateOutcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    #: The gate would ask about a call from a script, which raises no approval, so it did not run.
    ASK = "ask"


class GateAction(StrEnum):
    """What the gate answers for a tool call, and the rule a tool can be given in its place."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class GateDecider(StrEnum):
    POLICY = "policy"
    USER = "user"


class EventType(StrEnum):
    MODE_PINNED = "mode.pinned"
    TURN_STARTED = "turn.started"
    MESSAGE_DELTA = "message.delta"
    MESSAGE_COMPLETED = "message.completed"
    MODEL_COMPLETED = "model.completed"
    TOOL_CALL = "tool.call"
    TOOL_GATED = "tool.gated"
    TOOL_RESULT = "tool.result"
    WARNING = "warning"
    APPROVAL_REQUESTED = "approval.requested"
    TAKEOVER_REQUESTED = "takeover.requested"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_INTERRUPTED = "turn.interrupted"
    TURN_RATED = "turn.rated"
    RUN_DELEGATED = "run.delegated"
    RUN_STOPPED = "run.stopped"
    MEMORY_RECAPPED = "memory.recapped"
    MEMORY_RECALLED = "memory.recalled"
    MEMORY_CONSOLIDATED = "memory.consolidated"
    PROFILE_COUNTED = "profile.counted"
    ROUTINE_FAILURE_HANDLED = "routine.failure.handled"
    ROUTINE_FAILURES_RESET = "routine.failures.reset"
    SIGNAL_RECEIVED = "signal.received"
    WORKSPACE_REVERTED = "workspace.reverted"
    THREAD_COMPACTED = "thread.compacted"
    THREAD_TITLED = "thread.titled"
    NOTIFICATION_RAISED = "notification.raised"
    NOTIFICATION_ACCEPTED = "notification.accepted"
    NOTIFICATION_REFUSED = "notification.refused"
    VIEW_CHANGED = "view.changed"


class UserOrigin(ContractModel):
    kind: Literal["user"] = "user"


class RoutineTrigger(StrEnum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"
    CATCH_UP = "catch-up"
    SIGNAL = "signal"


class SignalAuth(StrEnum):
    TOKEN = "token"
    HMAC_SHA256 = "hmac-sha256"


RoutineName = NewType("RoutineName", str)
CronSchedule = NewType("CronSchedule", str)
DeliveryId = NewType("DeliveryId", str)
PromptVersion = NewType("PromptVersion", str)
ProfileVersion = NewType("ProfileVersion", str)
SystemPrompt = NewType("SystemPrompt", str)
# The forty-character hex id of a git tree: one workspace snapshot.
TreeId = NewType("TreeId", str)
#: A coding client's session, which a later run of the client can continue.
CodingSessionId = NewType("CodingSessionId", str)
#: Where an upload landed in the instance's workspace: `uploads/<YYYY-MM-DD>/<name>`.
UploadPath = NewType("UploadPath", str)


class ChangeStatus(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    DELETED = "deleted"
    RENAMED = "renamed"


class FileChange(ContractModel):
    path: str
    status: ChangeStatus
    additions: Annotated[int, Field(ge=0)]
    deletions: Annotated[int, Field(ge=0)]


class RoutineOrigin(ContractModel):
    """A routine's run. ``dreaming_stage`` says whether the routine was a dreaming stage when
    its turn started, so a later reader never reloads a routine file that may have changed."""

    kind: Literal["routine"] = "routine"
    name: RoutineName
    trigger: RoutineTrigger
    delivery_id: DeliveryId | None = None
    dreaming_stage: bool = False
    #: Whether the routine was a line's intake. Nothing reads it since a turn holds only its own
    #: thread (ADR 0133). Kept so a turn recorded with it still reads.
    intake: bool = False


class FactoryRunOrigin(ContractModel):
    """A step of a factory run, which started the turn as its agent step."""

    kind: Literal["factory-run"] = "factory-run"
    factory: FactoryName
    run_id: UUID
    step: StepId


class HomeInstanceOrigin(ContractModel):
    """The home instance, which asked the hub to start the turn after the user approved it."""

    kind: Literal["home-instance"] = "home-instance"


class ReminderTrigger(StrEnum):
    SCHEDULED = "scheduled"
    CATCH_UP = "catch-up"


class ReminderOrigin(ContractModel):
    """A reminder's firing. A catch-up fires late, after the instance was down when it came due."""

    kind: Literal["reminder"] = "reminder"
    reminder_id: UUID
    scheduled_for: datetime
    trigger: ReminderTrigger


Origin = Annotated[
    UserOrigin | RoutineOrigin | FactoryRunOrigin | HomeInstanceOrigin | ReminderOrigin,
    Field(discriminator="kind"),
]


class TurnStarted(ContractModel):
    type: Literal[EventType.TURN_STARTED] = EventType.TURN_STARTED
    message: str
    #: The skills *message* references, so a client knows which `/name` in it is one.
    skills: list[SkillName] = Field(default_factory=list)
    #: The uploads the user gave the turn. The transcript keeps their paths, never their bytes.
    uploads: list[UploadPath] = Field(default_factory=list)
    model: str
    permission_mode: PermissionMode | None = None
    origin: Origin = Field(default_factory=UserOrigin)
    prompt_version: PromptVersion | None = None
    #: The version of the profile and the standing facts the prompt held. None when it held
    #: neither.
    profile_version: ProfileVersion | None = None
    snapshot: TreeId | None = None


class ModePinned(ContractModel):
    type: Literal[EventType.MODE_PINNED] = EventType.MODE_PINNED
    mode: PermissionMode


class MessageDelta(ContractModel):
    type: Literal[EventType.MESSAGE_DELTA] = EventType.MESSAGE_DELTA
    text: str


class MessageStatus(StrEnum):
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class MessageCompleted(ContractModel):
    """One assistant message with visible text, recorded once when it ends (ADR 0141)."""

    type: Literal[EventType.MESSAGE_COMPLETED] = EventType.MESSAGE_COMPLETED
    message_id: UUID
    text: str
    status: MessageStatus


class StreamUpdate(ContractModel):
    """A live change to the draft of the message *message_id*. It has no sequence number, so it
    never enters the transcript store or moves a thread's head (ADR 0141)."""

    message_id: UUID
    #: The text the draft grew by.
    text: str


class CallVia(StrEnum):
    """What a tool call went through to reach its tool, when the model did not call the tool
    itself (ADR 0129)."""

    TOOL_SEARCH = "tool_search"
    SCRIPT = "script"


class ToolCall(ContractModel):
    type: Literal[EventType.TOOL_CALL] = EventType.TOOL_CALL
    call_id: str
    name: str
    arguments: dict[str, JsonValue]
    write: bool | None = None
    via: CallVia | None = None
    #: The call id of the run_code call whose script made this call.
    script_call_id: str | None = None


class ToolGated(ContractModel):
    type: Literal[EventType.TOOL_GATED] = EventType.TOOL_GATED
    call_id: str
    name: str
    action: GateOutcome
    rule: GateRule
    decided_by: GateDecider
    #: The user's reason for a denial, when they gave one.
    reason: str | None = None


def gate_denial_source(gate: ToolGated) -> str:
    return "the user" if gate.decided_by is GateDecider.USER else f'policy rule "{gate.rule}"'


class ToolResult(ContractModel):
    type: Literal[EventType.TOOL_RESULT] = EventType.TOOL_RESULT
    call_id: str
    name: str
    output: str
    error: bool
    duration_ms: int | None = None
    #: The whole output's size in characters, when it was over the cap and *output* holds its
    #: start and where it is saved (ADR 0121).
    size: int | None = None


class Warning(ContractModel):
    type: Literal[EventType.WARNING] = EventType.WARNING
    sources: tuple[str, ...]
    message: str


class PageWrite(ContractModel):
    """A write of a view's page, as its approval draws it (ADR 0131)."""

    #: The view's title, page and data as they would be after the write.
    title: str
    page: str
    data: dict[str, JsonValue]
    #: The page the view holds now, which the write's source is read against. None for a view
    #: that does not exist yet or was written for the view catalogue.
    stored_page: str | None


class ApprovalRequested(ContractModel):
    type: Literal[EventType.APPROVAL_REQUESTED] = EventType.APPROVAL_REQUESTED
    approval_id: UUID
    name: str
    arguments: dict[str, JsonValue]
    rule: GateRule
    #: What the approval shows beside the arguments, for a tool that says more about its call.
    preview: str | None = None
    #: The page a call that writes one would draw. None for any other call, and for one the
    #: view tool would refuse.
    page_write: PageWrite | None = None


class TakeoverRequested(ContractModel):
    """The turn waits while the user drives its browser, until the user finishes (ADR 0113)."""

    type: Literal[EventType.TAKEOVER_REQUESTED] = EventType.TAKEOVER_REQUESTED
    takeover_id: UUID
    #: Why the agent asks, such as a sign-in or a CAPTCHA it cannot pass.
    reason: str


class TokenTotals(ContractModel):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


class CompletionOutcome(StrEnum):
    WORK = "work"
    NO_WORK = "no-work"


class TurnCompleted(TokenTotals):
    type: Literal[EventType.TURN_COMPLETED] = EventType.TURN_COMPLETED
    outcome: CompletionOutcome = CompletionOutcome.WORK
    #: Whether the built-in line intake tool completed this turn.
    intake: bool = False
    snapshot: TreeId | None = None
    #: What the turn's own model calls cost at its model's price, or None when it has no price.
    cost: float | None = None


class ModelCompleted(TokenTotals):
    type: Literal[EventType.MODEL_COMPLETED] = EventType.MODEL_COMPLETED
    model: str
    duration_ms: int


class TurnFailed(TokenTotals):
    type: Literal[EventType.TURN_FAILED] = EventType.TURN_FAILED
    input_tokens: int = 0
    output_tokens: int = 0
    code: ErrorCode
    message: str
    snapshot: TreeId | None = None


class TurnInterrupted(TokenTotals):
    type: Literal[EventType.TURN_INTERRUPTED] = EventType.TURN_INTERRUPTED
    input_tokens: int = 0
    output_tokens: int = 0
    snapshot: TreeId | None = None


type TurnClosingPayload = TurnCompleted | TurnFailed | TurnInterrupted


class UsageSource(StrEnum):
    API = "api"
    CLAUDE_SUBSCRIPTION = "claude-subscription"
    CHATGPT_SUBSCRIPTION = "chatgpt-subscription"
    ANTIGRAVITY_SUBSCRIPTION = "antigravity-subscription"


class DelegatedRunOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    LIMITED = "limited"


class DelegatedRun(TokenTotals):
    """One run of an outside agent that a tool or a client step started, with its own tokens.

    A client that reports a running total across resumes, like a Codex thread, needs its
    previous reading subtracted. Only a limited run has ``resets_at``: when its plan window resets.
    """

    usage_source: UsageSource
    client: str
    models: list[str]
    duration_ms: Annotated[int, Field(ge=0)]
    client_turns: Annotated[int, Field(ge=0)]
    outcome: DelegatedRunOutcome
    resets_at: AwareDatetime | None = None
    #: The client session whose running total the run's tokens continue, when it has one.
    session: CodingSessionId | None = None

    @model_validator(mode="after")
    def _resets_at_only_when_limited(self) -> Self:
        limited = self.outcome is DelegatedRunOutcome.LIMITED
        if limited and self.resets_at is None:
            raise ValueError("A limited run needs resets_at, the time its plan window resets.")
        if not limited and self.resets_at is not None:
            raise ValueError(f"A {self.outcome} run has no resets_at; only a limited run has one.")
        return self


class RunDelegated(ContractModel):
    """A delegated run. A client step's names its step and attempt; a tool's names neither."""

    type: Literal[EventType.RUN_DELEGATED] = EventType.RUN_DELEGATED
    run: DelegatedRun
    step: StepId | None = None
    attempt: int | None = None


class RunStopped(ContractModel):
    """A factory run this instance handed in stopped, as the hub told it."""

    type: Literal[EventType.RUN_STOPPED] = EventType.RUN_STOPPED
    stop: RunStop


class ReportedRun(ContractModel):
    """A delegated run and the time it was recorded, which places it in a time range."""

    timestamp: datetime
    run: DelegatedRun


class WorkspaceReverted(ContractModel):
    """The workspace went from ``previous`` back to ``restored``, the target's before tree."""

    type: Literal[EventType.WORKSPACE_REVERTED] = EventType.WORKSPACE_REVERTED
    target_turn_id: UUID
    previous: TreeId
    restored: TreeId


class ThreadCompacted(TokenTotals):
    """The model is sent ``summary`` in place of the thread's messages before ``boundary``, the
    first message of the kept turns. The thread keeps every message (ADR 0123). The tokens are
    what ``model`` spent writing the summary."""

    type: Literal[EventType.THREAD_COMPACTED] = EventType.THREAD_COMPACTED
    summary: str
    #: How many of the thread's messages, from its first, the summary stands in for.
    boundary: Annotated[int, Field(ge=0)]
    model: str


class ThreadTitled(TokenTotals):
    """The recap model's title for a new thread, written from its first message and recorded on
    its first turn. The thread takes it while it still holds the title that message gave it. The
    tokens are what ``model`` spent writing it."""

    type: Literal[EventType.THREAD_TITLED] = EventType.THREAD_TITLED
    title: str
    model: str


class TurnVerdict(StrEnum):
    GOOD = "good"
    BAD = "bad"


class TurnRated(ContractModel):
    type: Literal[EventType.TURN_RATED] = EventType.TURN_RATED
    verdict: TurnVerdict
    reason: str | None = None


class MemoryRecapped(TokenTotals):
    type: Literal[EventType.MEMORY_RECAPPED] = EventType.MEMORY_RECAPPED
    node: NodeId | None
    model: str | None = None


class MemoryRecalled(ContractModel):
    """A memory search or open returned these facts and episodes to the turn.

    A ``kinby memory search`` in a factory run's coding session, and a workbench step's search
    or open the hub relays to the line's owner, are recorded on the run's thread instead, naming
    the step and the attempt.
    """

    type: Literal[EventType.MEMORY_RECALLED] = EventType.MEMORY_RECALLED
    nodes: tuple[NodeId, ...]
    step: StepId | None = None
    attempt: int | None = None
    session: CodingSessionId | None = None


class MemoryConsolidated(ContractModel):
    """A consolidation finished its writes. Every episode it lists is covered."""

    type: Literal[EventType.MEMORY_CONSOLIDATED] = EventType.MEMORY_CONSOLIDATED
    episodes: tuple[NodeId, ...]
    facts: tuple[NodeId, ...]


class ProfileCounted(ContractModel):
    """The provider's tokenizer counted a version of the profile and the standing facts, once for
    every turn that ran with it."""

    type: Literal[EventType.PROFILE_COUNTED] = EventType.PROFILE_COUNTED
    version: ProfileVersion
    tokens: int


class RoutineNoticeKind(StrEnum):
    FIRST_FAILURE = "first-failure"
    DISABLED = "disabled"


class RoutineNotice(ContractModel):
    kind: RoutineNoticeKind
    message: str
    thread_id: UUID
    turn_id: UUID


class RoutineFailureHandled(ContractModel):
    type: Literal[EventType.ROUTINE_FAILURE_HANDLED] = EventType.ROUTINE_FAILURE_HANDLED
    name: RoutineName
    notice: RoutineNotice | None = None


class RoutineFailuresReset(ContractModel):
    type: Literal[EventType.ROUTINE_FAILURES_RESET] = EventType.ROUTINE_FAILURES_RESET
    name: RoutineName


class DeliveryArrival(ContractModel):
    """What the transcript store keeps of a delivery: that it arrived, what it was and how big.
    Its body waits apart until its turn starts, and is not kept after (ADR 0117)."""

    delivery_id: DeliveryId | None = None
    content_type: str
    #: The body's length in bytes.
    size: int
    #: The body's SHA-256, in hex.
    sha256: str
    #: The few headers that say what arrived, such as GitHub's event type.
    headers: dict[str, str]
    #: The action a JSON body names, such as GitHub's "labeled".
    action: str | None = None
    received_at: AwareDatetime

    @property
    def reference(self) -> str:
        """How the delivery's turn names it, in its message and its code step's call."""
        return f"Delivery {self.delivery_id or f'sha256:{self.sha256}'}"


class SignalReceived(ContractModel):
    type: Literal[EventType.SIGNAL_RECEIVED] = EventType.SIGNAL_RECEIVED
    origin: RoutineOrigin
    delivery: DeliveryArrival


class WaitingApproval(ContractModel):
    """An approval a turn parked on, which a notification asks the user to answer."""

    turn_id: UUID
    request: ApprovalRequested


class WaitingTakeover(ContractModel):
    """A takeover a workbench's turn parked on, which the user finishes on the hub."""

    turn_id: UUID
    request: TakeoverRequested


class NotificationContent(ContractModel):
    """What an instance's notification says. The hub adds its header and link."""

    #: Where it came from: the routine, the step, or the thread's title.
    source: Annotated[str, Field(min_length=1)]
    title: Annotated[str, Field(min_length=1)]
    text: str
    #: What the user can reply with.
    options: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list, max_length=4)
    #: The approval its options answer, the ones APPROVAL_OPTIONS names.
    approval: WaitingApproval | None = None


class NotificationRaised(NotificationContent):
    """A notification the instance raises on its hub route, again on each scheduler pass, until
    the hub answers it."""

    type: Literal[EventType.NOTIFICATION_RAISED] = EventType.NOTIFICATION_RAISED


class NotificationAccepted(ContractModel):
    """The hub took the notification, and sends it through its channels."""

    type: Literal[EventType.NOTIFICATION_ACCEPTED] = EventType.NOTIFICATION_ACCEPTED
    #: The sequence of the thread's notification.raised event.
    raised: int
    notification_id: UUID


class NotificationRefused(ContractModel):
    """The hub refused the notification, so it is never sent."""

    type: Literal[EventType.NOTIFICATION_REFUSED] = EventType.NOTIFICATION_REFUSED
    #: The sequence of the thread's notification.raised event.
    raised: int
    reason: str


#: A view's id, a short slug like a routine's name, which names its file in the instance.
type ViewId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]


class ViewChange(StrEnum):
    CREATED = "created"
    CHANGED = "changed"
    DELETED = "deleted"


class ViewChanged(ContractModel):
    """A turn wrote or deleted a view. The view's content stays in the view."""

    type: Literal[EventType.VIEW_CHANGED] = EventType.VIEW_CHANGED
    view: ViewId
    title: str
    change: ViewChange


Payload = Annotated[
    ModePinned
    | TurnStarted
    | MessageDelta
    | MessageCompleted
    | ModelCompleted
    | ToolCall
    | ToolGated
    | ToolResult
    | Warning
    | ApprovalRequested
    | TakeoverRequested
    | TurnCompleted
    | TurnFailed
    | TurnInterrupted
    | TurnRated
    | RunDelegated
    | RunStopped
    | MemoryRecapped
    | MemoryRecalled
    | MemoryConsolidated
    | ProfileCounted
    | RoutineFailureHandled
    | RoutineFailuresReset
    | SignalReceived
    | WorkspaceReverted
    | ThreadCompacted
    | ThreadTitled
    | NotificationRaised
    | NotificationAccepted
    | NotificationRefused
    | ViewChanged,
    Field(discriminator="type"),
]


def is_turn_closing(payload: Payload) -> TypeIs[TurnClosingPayload]:
    return isinstance(payload, TurnCompleted | TurnFailed | TurnInterrupted)


class Event(ContractModel):
    sequence: int
    thread_id: UUID
    turn_id: UUID
    payload: Payload
    timestamp: datetime

    @property
    def type(self) -> EventType:
        return self.payload.type


class ThreadSubscribeCommand(ContractModel):
    thread_id: UUID
    after_sequence: Annotated[int, Field(ge=0)] = 0


class ThreadTurnStartCommand(ContractModel):
    thread_id: UUID
    message: str
    #: The skills the message references, whose bodies the model reads with it.
    skills: list[SkillName] = Field(default_factory=list)
    #: The uploads the turn names, as `upload.put` returned them.
    uploads: list[UploadPath] = Field(default_factory=list)


#: The most one upload holds, in bytes.
UPLOAD_BYTES = 10 * 1024 * 1024
#: The largest frame an instance's own sockets take: an upload, base64-encoded, and its call.
CLIENT_FRAME_BYTES = UPLOAD_BYTES * 4 // 3 + 1024 * 1024


class UploadPutCommand(ContractModel):
    #: The file's name on the user's machine. The instance makes it safe for a path.
    name: str
    content: Annotated[Base64Bytes, Field(max_length=UPLOAD_BYTES)]


class UploadPutResult(ContractModel):
    path: UploadPath


class UploadGetCommand(ContractModel):
    path: UploadPath


class UploadGetResult(ContractModel):
    #: base64-encoded.
    content: str


class ThreadAskCommand(ContractModel):
    message: str
    #: The skills the message references, whose bodies the model reads with it.
    skills: list[SkillName] = Field(default_factory=list)


class ThreadTurnDiffCommand(ContractModel):
    thread_id: UUID
    turn_id: UUID


class ThreadTurnRevertCommand(ContractModel):
    thread_id: UUID
    turn_id: UUID
    #: Interrupt the live routine runs in the revert's way first. A user's turn is never one.
    interrupt_routines: bool = False


class ThreadTurnRevertPreviewCommand(ContractModel):
    thread_id: UUID
    turn_id: UUID
    #: Interrupt the live routine runs in the preview's way first, as a revert does.
    interrupt_routines: bool = False


class ThreadTurnRevertPreviewResult(ContractModel):
    turn_id: UUID
    files: list[FileChange]


class ThreadTurnListCommand(ContractModel):
    thread_id: UUID


class ThreadTurnListResult(ContractModel):
    turn_ids: list[UUID]


class ThreadTurnTargetListCommand(ContractModel):
    thread_id: UUID


class TurnTarget(ContractModel):
    """One turn or workspace revert that a workspace operation can target."""

    turn_id: UUID
    closed: bool


class ThreadTurnTargetListResult(ContractModel):
    targets: list[TurnTarget]


class ThreadTurnDiffResult(ContractModel):
    turn_id: UUID
    before: TreeId
    after: TreeId
    files: list[FileChange]
    patch: str


class ThreadModeSetCommand(ContractModel):
    thread_id: UUID
    mode: PermissionMode


class ThreadTurnInterruptCommand(ContractModel):
    thread_id: UUID


class ThreadCompactCommand(ContractModel):
    thread_id: UUID
    #: What the summary should keep for the work that comes next.
    focus: str | None = None


class ThreadContextGetCommand(ContractModel):
    thread_id: UUID


class ContextCategory(StrEnum):
    """What fills a thread's context size, one row of its breakdown each."""

    #: The preamble, the behavior prompt, the workspace conventions, the standing facts and the
    #: environment.
    SYSTEM_PROMPT = "system_prompt"
    PROFILE = "profile"
    SKILLS_CATALOGUE = "skills_catalogue"
    CORE_TOOLS = "core_tools"
    AUTHORED_TOOLS = "authored_tools"
    MCP_TOOLS = "mcp_tools"
    #: The user's messages and the model's answers and tool calls.
    TEXT = "text"
    TOOL_RESULTS = "tool_results"
    SKILL_BODIES = "skill_bodies"
    COMPACTION_SUMMARY = "compaction_summary"


class ContextRow(ContractModel):
    category: ContextCategory
    tokens: Annotated[int, Field(ge=0)]


class ThreadContextResult(ContractModel):
    """What fills the thread's context size, computed when asked for and stored nowhere
    (ADR 0124)."""

    #: The input tokens of the thread's latest model call. None before its first one, and after
    #: a compaction until the next.
    context_size: int | None
    #: Each category measured in characters as the model is sent it, scaled to add up to
    #: ``context_size``. Empty when there is none, or when the latest model call's turn failed or
    #: stopped and kept none of what it sent. A compaction summary row only for a compacted
    #: thread.
    rows: list[ContextRow]


class ThreadTurnRateCommand(ContractModel):
    thread_id: UUID
    turn_id: UUID
    verdict: TurnVerdict
    reason: str | None = None


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"
    #: Approve, and grant the tool to the routine whose turn asked (ADR 0112).
    ALLOW_IN_ROUTINE = "allow_in_routine"
    #: Approve, and mark the authored tool that asked read-only (ADR 0109).
    MARK_READ_ONLY = "mark_read_only"


#: The options of a notification that asks for an approval, and the decision each one gives.
APPROVAL_OPTIONS = {
    "Approve": ApprovalDecision.APPROVE,
    "Always allow in this routine": ApprovalDecision.ALLOW_IN_ROUTINE,
    "Deny": ApprovalDecision.DENY,
}


class ThreadApprovalRespondCommand(ContractModel):
    thread_id: UUID
    approval_id: UUID
    decision: ApprovalDecision
    #: What the model should do instead. Only a denial carries one.
    reason: str | None = None

    @model_validator(mode="after")
    def _reason_only_on_deny(self) -> Self:
        if self.decision is not ApprovalDecision.DENY and self.reason is not None:
            raise ValueError("An approval takes no reason; only a denial does.")
        return self


class TakeoverPointer(ContractModel):
    """The user's mouse at a point of the page, in the pixels of the live view's frames."""

    type: Literal["pointer"] = "pointer"
    action: Literal["move", "down", "up"]
    x: float
    y: float


class TakeoverWheel(ContractModel):
    """The user's wheel, scrolling the page where the mouse is."""

    type: Literal["wheel"] = "wheel"
    delta_x: float
    delta_y: float


class TakeoverKey(ContractModel):
    """A key the user pressed, as Playwright names it: a character, Enter or Control+A."""

    type: Literal["key"] = "key"
    key: Annotated[str, Field(min_length=1)]


TakeoverInput = Annotated[
    TakeoverPointer | TakeoverWheel | TakeoverKey, Field(discriminator="type")
]


class ThreadTakeoverStartCommand(ContractModel):
    """Watch the page of the instance's turn parked on a takeover, frame by frame. The hub keeps
    the page (ADR 0114)."""

    #: The instance, or the workbench whose agent step's turn parked on the takeover.
    instance_id: UUID
    turn_id: UUID


class TakeoverFrame(ContractModel):
    """One frame of the live view: the page as a JPEG image, base64-encoded."""

    data: str


class ThreadTakeoverInputCommand(ContractModel):
    """Pass the user's mouse or keyboard to the page of the instance's turn parked on a
    takeover."""

    #: The instance, or the workbench whose agent step's turn parked on the takeover.
    instance_id: UUID
    turn_id: UUID
    input: TakeoverInput


class ThreadTakeoverInputResult(ContractModel):
    pass


class ThreadTakeoverFinishCommand(ContractModel):
    """Resume the turn parked on the takeover, with its page as the user left it."""

    instance_id: UUID
    thread_id: UUID
    turn_id: UUID
    takeover_id: UUID
    #: Save the page's signed-in state as the instance's profile by this name first.
    profile: BrowserProfileName | None = None


class ThreadTakeoverResumeCommand(ContractModel):
    """Resume the turn parked on the takeover, which the user finished on the hub."""

    thread_id: UUID
    takeover_id: UUID


class BrowserTakeoverStartCommand(ContractModel):
    """Open a browser for the instance at *url* with no turn, for the user to sign in and save as
    a profile, and watch it frame by frame. The browser closes when the watching stops."""

    instance_id: UUID
    #: Chosen by the caller, which names the takeover with it while it watches.
    takeover_id: UUID
    url: str


class BrowserTakeoverInputCommand(ContractModel):
    """Pass the user's mouse or keyboard to the browser of a takeover with no turn."""

    instance_id: UUID
    takeover_id: UUID
    input: TakeoverInput


class BrowserTakeoverFinishCommand(ContractModel):
    """Save the browser of a takeover with no turn as a profile, and close it."""

    instance_id: UUID
    takeover_id: UUID
    profile: BrowserProfileName


class AcceptedResult(ContractModel):
    thread_id: UUID
    turn_id: UUID
    sequence: int


def accepted(event: Event) -> AcceptedResult:
    """The result a command returns for the event it appended."""
    return AcceptedResult(
        thread_id=event.thread_id,
        turn_id=event.turn_id,
        sequence=event.sequence,
    )


class ThreadCreateCommand(ContractModel):
    title: str | None = None


class ThreadCreateResult(ContractModel):
    id: UUID
    created_at: datetime


class ThreadFilter(StrEnum):
    #: The threads the sidebar shows: those not archived that the user started, the user
    #: started a turn in, or that failed, and any awaiting approval.
    SIDEBAR = "sidebar"
    ALL = "all"
    ARCHIVED = "archived"


class ThreadCursor(ContractModel):
    """Where a page of threads ends: its last thread's activity and id, which the list sorts by."""

    last_activity_at: datetime
    id: UUID


class ThreadListCommand(ContractModel):
    filter: ThreadFilter = ThreadFilter.SIDEBAR
    #: Only this routine's runs, within the filter.
    routine: RoutineName | None = None
    #: Where the previous page ended. The next page holds the threads that sort below it.
    cursor: ThreadCursor | None = None
    #: The most threads on a page. Null puts every thread on one page.
    limit: int | None = Field(default=50, ge=1)


class ThreadRenameCommand(ContractModel):
    thread_id: UUID
    #: Trimmed before it is checked, so a title of spaces is empty.
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ThreadArchiveCommand(ContractModel):
    thread_id: UUID


class ThreadUnarchiveCommand(ContractModel):
    thread_id: UUID


class ThreadStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_TAKEOVER = "awaiting_takeover"
    AWAITING_REPLY = "awaiting_reply"
    FAILED = "failed"


class ThreadSummary(ContractModel):
    id: UUID
    title: str | None
    created_at: datetime
    status: ThreadStatus
    #: The time of the thread's last event, or its creation time when it has none.
    last_activity_at: datetime
    #: The pinned mode, or the instance's default when none is pinned, capped at the ceiling.
    mode: PermissionMode
    mode_pinned: bool
    archived: bool
    #: Who started the thread's first turn: the user, or the routine whose run it is.
    origin: Origin
    #: The approval the thread's turn is parked on, set exactly while it awaits approval.
    approval: ApprovalRequested | None = None


class ThreadListResult(ContractModel):
    #: The most recently active first, and by id between threads active at the same moment.
    threads: list[ThreadSummary]
    #: The highest mode the instance lets a thread pin.
    ceiling: PermissionMode
    #: What the next page starts below, or null on the last page.
    cursor: ThreadCursor | None


class IntendedState(StrEnum):
    STOPPED = "stopped"
    RUNNING = "running"
    #: The container is gone on purpose. The data and the record stay for a restoration.
    REMOVED = "removed"
    #: The owned storage is gone too. The record stays so its operations remain readable.
    DELETED = "deleted"


class ProcessState(StrEnum):
    MISSING = "missing"
    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


class Readiness(StrEnum):
    NOT_RUNNING = "not-running"
    STARTING = "starting"
    READY = "ready"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


class StorageKind(StrEnum):
    BIND = "bind"
    VOLUME = "volume"


class StorageItem(ContractModel):
    kind: StorageKind
    source: str
    destination: str
    writable: bool


#: A factory's name, which is also its folder's name on the hub.
type FactoryName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]

#: One of the image recipes kinby ships, by its file's name.
type RecipeName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")]


#: A hub secret's name: free text, unique on the hub.
type HubSecretName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SetupFieldKind(StrEnum):
    """Where a setup field's value lands: the instance's configuration, or its secrets."""

    CONFIG = "config"
    SECRET = "secret"


class SetupFieldType(StrEnum):
    """How a client asks for a setup field's value, and so what the value is."""

    TEXT = "text"
    MULTILINE = "multiline"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    CHOICE = "choice"
    #: One address, like someone@example.com.
    EMAIL = "email"
    #: An absolute URL with a scheme and a host, like https://github.com/owner/name.git.
    URL = "url"


#: A setup value: text for text, multiline, choice, email and URL fields, a bool, or a whole number.
type SetupValue = bool | int | str


class TargetFile(StrEnum):
    """The instance file a template's configuration field lands in."""

    KINBY_TOML = "kinby.toml"


class SetupTarget(ContractModel):
    """Where a configuration value lands: a file, and a dotted key inside it."""

    file: TargetFile
    key: str


class SetupField(ContractModel):
    """One value a prepared image asks for before an instance exists."""

    name: str
    label: str
    description: str
    kind: SetupFieldKind
    type: SetupFieldType
    required: bool
    #: What the field holds when the user sends nothing. A secret never has one.
    default: SetupValue | None = None
    #: The values a choice field offers. Only a choice field has them.
    choices: list[str] | None = None
    #: Where an instance template's own configuration field landed. Kept so a description an
    #: image stored before templates went still reads.
    target: SetupTarget | None = None


class SubscriptionLogin(ContractModel):
    """One sign-in an image or a factory declares, run in a setup container (ADR 0065)."""

    id: str
    label: str
    description: str
    #: What the setup container runs instead of kinby.
    command: list[str]
    #: Where the login's own named volume mounts, in the instance and in the setup container.
    volume: str
    #: Finds the URL and the one-time code in the command's output, as named groups.
    prompt_pattern: str


class DeclaredSetup(ContractModel):
    """The setup fields an instance asks for, the built-in fields first, and its logins."""

    setup_fields: list[SetupField]
    #: Descriptions stored before logins existed have none.
    logins: list[SubscriptionLogin] = Field(default_factory=list)


class ImagePrepareCommand(ContractModel):
    """Prepare kinby's base image, the one an instance runs on."""


class ImagePrepareResult(ContractModel):
    operation_id: UUID


class ImageDescribeCommand(ContractModel):
    """Read what the prepared image declares. It never builds."""


class AvatarShape(StrEnum):
    CIRCLE = "circle"
    SQUIRCLE = "squircle"
    SQUARE = "square"


class AvatarColor(StrEnum):
    """A name from a fixed palette. A client maps each name to colors of its own theme."""

    BLUE = "blue"
    VIOLET = "violet"
    GREEN = "green"
    AMBER = "amber"
    RED = "red"
    GRAY = "gray"


class Avatar(ContractModel):
    """How a client draws an instance. The hub keeps it, not the instance directory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    shape: AvatarShape
    color: AvatarColor


#: What an instance draws when nobody chose: a circle in the palette's first color.
DEFAULT_AVATAR = Avatar(shape=AvatarShape.CIRCLE, color=AvatarColor.BLUE)


class InstanceCreateCommand(ContractModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    #: The instance's name.
    manifest_id: Annotated[str, Field(min_length=1)]
    persona_name: Annotated[str, Field(min_length=1)] | None = None
    #: The value of the built-in model field. The hub checks it with the other setup values.
    model: str
    revision: Annotated[str, Field(min_length=1)] = "HEAD"
    #: Values for the configuration fields the prepared image declares, by field name.
    config: dict[str, SetupValue] = Field(default_factory=dict)
    #: Values for its secret fields, and any other variables the instance should hold.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    #: The hub secret each secret field takes and stays linked to, by field name. A field takes
    #: a typed value or a hub secret, not both.
    hub_secrets: dict[str, HubSecretName] = Field(default_factory=dict)
    #: The name each typed secret is saved under as a hub secret, by field name. The field then
    #: links it.
    save_to_hub: dict[str, HubSecretName] = Field(default_factory=dict)
    avatar: Avatar = DEFAULT_AVATAR
    #: The library skills the instance picks, copied in after kinby's defaults.
    picks: list[SkillName] = Field(default_factory=list)

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class InstanceListCommand(ContractModel):
    #: List the removed instances whose records and storage the hub retains, not the active ones.
    removed: bool = False


class InstanceStartCommand(ContractModel):
    instance_id: UUID


class InstanceStatusCommand(ContractModel):
    instance_id: UUID


class InstanceStopCommand(ContractModel):
    instance_id: UUID
    force: bool = False


class InstanceRecreateCommand(ContractModel):
    instance_id: UUID


class InstanceRemoveCommand(ContractModel):
    """Drain and remove one instance's container. Its data and its record stay behind."""

    instance_id: UUID


class InstanceRestoreCommand(ContractModel):
    """Bring a removed instance back from its retained record, stopped."""

    instance_id: UUID


class InstanceDeletePreviewCommand(ContractModel):
    """Preview a removed instance's permanent deletion. It reads the retained inventory only."""

    instance_id: UUID


class InstanceDeletePreviewResult(ContractModel):
    """Exactly what a deletion removes: the removed instance's owned directories and volumes."""

    instance_id: UUID
    #: As the hub sees them, with every symlink resolved.
    directories: list[Path]
    volumes: list[str]
    #: Writable binds the hub cannot see, as Docker host paths. They stay on the host.
    retained: list[str]


class InstanceDeleteCommand(ContractModel):
    """Delete the previewed targets. A target that changed since the preview stops it."""

    instance_id: UUID
    directories: list[Path]
    volumes: list[str]


class InstanceUpdateCommand(ContractModel):
    """Move one instance to the image a revision prepares."""

    instance_id: UUID
    revision: Annotated[str, Field(min_length=1)]


class InstanceSecretsSetCommand(ContractModel):
    """Replace the named values in one instance's secrets. The result carries none of them back."""

    model_config = ConfigDict(hide_input_in_errors=True)

    instance_id: UUID
    #: Typed values, by field name. A typed value for a linked field removes its link.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    #: The hub secret each field takes and stays linked to, by field name.
    hub_secrets: dict[str, HubSecretName] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _names_a_field(self) -> Self:
        if not self.secrets and not self.hub_secrets:
            raise ValueError("Name at least one secret to set or link.")
        return self

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class InstanceLogsCommand(ContractModel):
    instance_id: UUID
    #: The last lines to return. Null returns the whole log.
    tail: Annotated[int, Field(gt=0)] | None = 200


class InstanceRelayReadCommand(ContractModel):
    """One read of an instance, which the hub makes with that instance's control token."""

    instance_id: UUID
    #: An instance method among the hub's relayed reads, such as "routine.list".
    method: str
    params: dict[str, JsonValue] = Field(default_factory=dict)


class InstanceRelayReadResult(ContractModel):
    #: What the instance answered the read with.
    result: dict[str, JsonValue]


class HubWriteCommand(ContractModel):
    """One hub tool's write, which the hub runs once it saw the user approve that exact call."""

    approval_id: UUID
    #: The hub tool the user approved, such as "instance_create".
    tool: str
    #: The call's arguments, as the user approved them.
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class HubWriteResult(ContractModel):
    #: What the hub answered the write with.
    result: dict[str, JsonValue]


class InstanceLoginStartCommand(ContractModel):
    """Run one of the instance's subscription logins in a setup container."""

    instance_id: UUID
    login_id: Annotated[str, Field(min_length=1)]


#: The version of the contract an instance speaks, reported before a lifecycle operation.
CONTRACT_VERSION = "1"


class Capability(StrEnum):
    """What an instance's contract server can do. A hub reads it before acting on the instance."""

    WS = "ws"
    DRAIN = "drain"
    #: step.run answers once per run, step and attempt, however often it is sent (ADR 0107).
    STEP_ONCE = "step_once"


class InstanceProbeCommand(ContractModel):
    pass


class RecreateReason(StrEnum):
    """A change a running instance applies only once it is recreated."""

    SECRETS = "secrets"


class InstanceProbeResult(ContractModel):
    contract_version: str
    capabilities: list[Capability]


class DrainState(StrEnum):
    """How an instance's accepted work ended when it drained."""

    DRAINED = "drained"
    INTERRUPTED = "interrupted"


class InstanceDrainCommand(ContractModel):
    force: bool = False


class InstanceDrainResult(ContractModel):
    state: DrainState


class OperationGetCommand(ContractModel):
    operation_id: UUID


class LifecycleOperationResult(ContractModel):
    operation_id: UUID
    instance_id: UUID


class RevisionBehind(ContractModel):
    """The instance runs another kinby revision than the hub's checkout, so an update is there."""

    code: Literal["revision_behind"] = "revision_behind"
    message: str
    instance_revision: str
    hub_revision: str


class HubRouteMissing(ContractModel):
    """The instance's environment lacks the hub route or scopes the registry grants it, or holds
    others, so an update is there."""

    code: Literal["hub_route_missing"] = "hub_route_missing"
    message: str


class McpServerFailed(ContractModel):
    """An MCP server the instance picked failed to start or list its tools at its last turn, which
    ran without them."""

    code: Literal["mcp_server_failed"] = "mcp_server_failed"
    message: str
    server: McpServerName


class ZeroRecall(ContractModel):
    """Work over the last 24 hours recalled no fact while the instance holds live facts: its
    recall share dropped to zero."""

    code: Literal["zero_recall"] = "zero_recall"
    message: str
    #: The line whose factory runs did the work, None for the instance's own turns.
    line_id: UUID | None = None
    #: The line's factory and the name of its workbench, which tell two lines apart. None for the
    #: instance's own turns.
    factory: FactoryName | None = None
    workbench: str | None = None
    #: The work in the last 24 hours.
    work: int


InstanceNotice = Annotated[
    RevisionBehind | HubRouteMissing | McpServerFailed | ZeroRecall,
    Field(discriminator="code"),
]


class InstanceSummary(ContractModel):
    instance_id: UUID
    manifest_id: str
    persona_name: str | None
    source_revision: str
    image_id: str
    intended_state: IntendedState
    #: What the runtime saw when the list was read, as `instance.status` reports it.
    process: ProcessState
    runtime_id: str
    storage: list[StorageItem]
    avatar: Avatar
    #: A declared login or an MCP sign-in is not signed in, or a required secret is not set.
    setup_pending: bool
    #: What the user may want to act on, such as an update the hub offers. None of them stops
    #: the instance.
    notices: list[InstanceNotice]
    #: Whether the instance registry marks it the home instance.
    home: bool
    #: The runtime's word for the process, such as "restarting" beside `starting`.
    detail: str = ""


class InstanceListResult(ContractModel):
    instances: list[InstanceSummary]


class LoginState(StrEnum):
    """How an instance's subscription login or MCP sign-in stands: not signed in yet, or how its
    last one ended."""

    PENDING = "pending"
    SIGNED_IN = "signed_in"
    FAILED = "failed"


class LoginSetup(ContractModel):
    """One subscription login an instance declares, its state, and its sign-in while one runs."""

    id: str
    label: str
    description: str
    state: LoginState
    operation_id: UUID | None = None


class SecretSetup(ContractModel):
    """One secret field an instance declares, and whether it holds a value. Never the value."""

    name: str
    #: The environment variable the value lands in. The API key's has none while the instance's
    #: model cannot be read.
    variable: str | None
    label: str
    required: bool
    is_set: bool
    #: The hub secret the field is linked to, if any.
    hub_secret: HubSecretName | None = None
    #: The picked MCP servers whose entries need the variable.
    mcp_servers: list[McpServerName] = Field(default_factory=list)


class McpSignInSetup(ContractModel):
    """The MCP sign-in of one picked MCP server that asks for one, and how it stands."""

    server: McpServerName
    state: LoginState
    #: Why the last sign-in failed, while it stands failed.
    detail: str | None = None


class InstanceMcpSignInStartCommand(ContractModel):
    """Start the MCP sign-in of one of the instance's picked MCP servers."""

    instance_id: UUID
    server: McpServerName
    #: Where the user reaches the web app, such as https://kinby.example.com. The server's page
    #: sends the user back under it when the hub has no public URL.
    origin: str


class McpSignInStartResult(ContractModel):
    #: The server's page where the user approves the sign-in.
    authorization_url: str


class McpRouteCommand(ContractModel):
    """Get the hub's route to one of the calling instance's remote MCP servers."""

    server: McpServerName


class McpRouteResult(ContractModel):
    #: Where the instance reaches the server through the hub.
    url: str
    #: The bearer token the route takes, for this instance and server only, until it expires.
    token: str


class InstanceMcpSignOutCommand(ContractModel):
    """Delete what the hub keeps of one picked MCP server's sign-in."""

    instance_id: UUID
    server: McpServerName


class InstanceSetup(ContractModel):
    """What an instance declares it needs, as its stored descriptor has it, and what is done."""

    logins: list[LoginSetup]
    secrets: list[SecretSetup]
    #: By server.
    mcp_sign_ins: list[McpSignInSetup] = Field(default_factory=list)

    @property
    def pending(self) -> bool:
        """A login or an MCP sign-in is not signed in, or a required secret is not set."""
        return (
            any(login.state is not LoginState.SIGNED_IN for login in self.logins)
            or any(sign_in.state is not LoginState.SIGNED_IN for sign_in in self.mcp_sign_ins)
            or any(secret.required and not secret.is_set for secret in self.secrets)
        )


class RepositoryCommandList(ContractModel):
    """One of a workbench's lists of repository commands, its commands in the order they run."""

    name: CommandListName
    commands: list[str]


class InstanceStatusResult(ContractModel):
    instance_id: UUID
    process: ProcessState
    readiness: Readiness
    setup: InstanceSetup
    #: Whether the instance registry marks it the home instance.
    home: bool
    detail: str = ""
    #: The lifecycle operation still running, so a client that lost its response finds it again.
    active_operation_id: UUID | None = None
    #: What waits on a container recreation. A start applies them to a stopped instance.
    recreate_reasons: list[RecreateReason]
    #: Whether the hub opens browsers for it: it runs a browser service, and the instance's
    #: manifest turns the browser on.
    browser: bool = False


class InstanceLogsResult(ContractModel):
    instance_id: UUID
    text: str


class WorkbenchCreateCommand(ContractModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    name: Annotated[str, Field(min_length=1)]
    #: The recipe its one image is built from. None builds kinby's base image.
    recipe: RecipeName | None = None
    #: The git URL its workspace is cloned from. None keeps a plain folder.
    workspace_source: Annotated[str, Field(min_length=1)] | None = None
    #: Values that are not secrets, by name. They read back in the workbench's record.
    values: dict[str, SetupValue] = Field(default_factory=dict)
    #: Secrets, by the variable each lands in. They never read back.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    #: The hub secret each variable takes and stays linked to, by variable.
    hub_secrets: dict[str, HubSecretName] = Field(default_factory=dict)
    #: The subscription logins it holds, each signed in through workbench.login.start.
    logins: list[SubscriptionLogin] = Field(default_factory=list)
    #: Whether its agent steps get a browser, whose session it keeps between runs.
    browser: bool = False

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class Workbench(ContractModel):
    """A workbench's record. It names its secrets and never carries their values."""

    workbench_id: UUID
    name: str
    recipe: RecipeName | None
    workspace_source: str | None
    values: dict[str, SetupValue]
    #: The variables its secrets land in.
    secrets: list[str]
    #: The hub secret each linked variable takes, by variable.
    hub_secrets: dict[str, HubSecretName]
    intended_state: IntendedState
    #: What the runtime saw when the record was read.
    process: ProcessState
    #: The runtime's word for the process, such as "restarting" beside `starting`.
    detail: str = ""
    #: What its container applies only once it is recreated.
    recreate_reasons: list[RecreateReason]
    #: Its lists of repository commands, by name.
    repository_commands: list[RepositoryCommandList]
    #: Its subscription logins, and how each stands.
    logins: list[LoginSetup] = Field(default_factory=list)
    browser: bool = False


class WorkbenchListCommand(ContractModel):
    #: List the removed workbenches whose records and storage the hub retains, not the active ones.
    removed: bool = False


class WorkbenchListResult(ContractModel):
    workbenches: list[Workbench]


class WorkbenchGetCommand(ContractModel):
    workbench_id: UUID


class WorkbenchStartCommand(ContractModel):
    workbench_id: UUID


class WorkbenchLoginStartCommand(ContractModel):
    """Run one of the workbench's subscription logins in a setup container."""

    workbench_id: UUID
    login_id: Annotated[str, Field(min_length=1)]


class WorkbenchLoginAddCommand(ContractModel):
    """Give the workbench one more subscription login, not signed in yet. Its volume mounts once
    the workbench's container is recreated, and a volume already at its place is the one it keeps.
    The result is the workbench's record."""

    workbench_id: UUID
    login: SubscriptionLogin


class WorkbenchStopCommand(ContractModel):
    workbench_id: UUID
    force: bool = False


class WorkbenchRecreateCommand(ContractModel):
    workbench_id: UUID


class WorkbenchUpdateCommand(ContractModel):
    """Move one workbench to the image its recipe builds at a revision."""

    workbench_id: UUID
    revision: Annotated[str, Field(min_length=1)]


class WorkbenchRemoveCommand(ContractModel):
    """Drain and remove one workbench's container. Its data and its record stay behind."""

    workbench_id: UUID


class WorkbenchRestoreCommand(ContractModel):
    """Bring a removed workbench back from its retained record, stopped."""

    workbench_id: UUID


class WorkbenchSecretsSetCommand(ContractModel):
    """Replace the named values in one workbench's secrets. The result carries none of them back."""

    model_config = ConfigDict(hide_input_in_errors=True)

    workbench_id: UUID
    #: Typed values, by variable. A typed value for a linked variable removes its link.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    #: The hub secret each variable takes and stays linked to, by variable.
    hub_secrets: dict[str, HubSecretName] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _names_a_variable(self) -> Self:
        if not self.secrets and not self.hub_secrets:
            raise ValueError("Name at least one secret to set or link.")
        return self

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class WorkbenchCommandsSetCommand(ContractModel):
    """Set one workbench's list of repository commands *name* to *commands*, replacing the whole
    list. The result is the workbench's record."""

    workbench_id: UUID
    name: CommandListName
    commands: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]]


class WorkbenchMemorySearchCommand(ContractModel):
    """Search the memory of the owner of the run's line, for a step of the run. Only the nodes
    marked with the workbench and the unmarked match."""

    #: A run of a line the workbench carries.
    run_id: UUID
    step: StepId
    attempt: int | None = None
    query: str
    #: Inclusive. Without a date bound only facts match, and episodes only when no fact does.
    after: date | None = None
    #: Inclusive.
    before: date | None = None


class WorkbenchMemoryOpenCommand(ContractModel):
    """Open a node of the memory of the owner of the run's line, for a step of the run. A node
    marked with another workbench is refused."""

    #: A run of a line the workbench carries.
    run_id: UUID
    step: StepId
    attempt: int | None = None
    node: NodeId


class WorkbenchFileReadCommand(ContractModel):
    """Read one UTF-8 text file of a workbench's workspace."""

    workbench_id: UUID
    #: Relative to the workspace, which it must not leave, through a link either.
    path: Annotated[str, Field(min_length=1)]


class WorkbenchFileReadResult(ContractModel):
    #: Cut at bash's output cap.
    text: str


class WorkbenchDirectoryListCommand(ContractModel):
    """List one directory of a workbench's workspace."""

    workbench_id: UUID
    #: Relative to the workspace, which it must not leave, through a link either.
    path: Annotated[str, Field(min_length=1)] = "."


class WorkbenchDirectoryListResult(ContractModel):
    #: Its entries' names, sorted, each directory's ending in a slash.
    entries: list[str]


class WorkbenchCommandRunCommand(ContractModel):
    """Run one shell read in a workbench's workspace: a bash command whose programs only read, on
    paths inside the workspace (ADR 0119). Any other command is refused."""

    workbench_id: UUID
    command: Annotated[str, Field(min_length=1)]


class WorkbenchCommandRunResult(ContractModel):
    #: Led by a nonzero exit code, and cut at bash's output cap.
    output: str


class WorkbenchDeleteCommand(ContractModel):
    """Drain the workbench, remove its container, and delete its directory and named volumes. A
    removed workbench has no container left to drain."""

    workbench_id: UUID


class WorkbenchOperationResult(ContractModel):
    """The lifecycle operation a workbench method started, read through `operation.get`."""

    operation_id: UUID
    workbench_id: UUID


class WorkbenchCreateResult(WorkbenchOperationResult):
    #: The record as the hub accepted it, before its creation finished.
    workbench: Workbench


class LineSetupDescribeCommand(ContractModel):
    """Read what setting a factory up on a workbench asks for. It changes nothing."""

    factory: FactoryName
    #: The chosen workbench. None asks for a new one.
    workbench_id: UUID | None = None
    #: The line's model, whose key a kinby agent step that names no model needs.
    model: Annotated[str, Field(min_length=1)] | None = None


class LineSetupDescription(ContractModel):
    """What a line setup asks for: on a chosen workbench, only what the factory requires and the
    workbench lacks; on a new one, all the factory requires and what a workbench needs."""

    #: What a new workbench needs beside the factory's requirements. Empty for a chosen one.
    workbench: list[SetupField]
    #: By the variable each lands in, the key of each kinby agent step's model among them.
    secrets: list[SetupField]
    #: The named values.
    values: list[SetupField]
    #: The lists of repository commands, by name.
    commands: list[CommandListName]
    #: The logins to sign in on the workbench, through workbench.login.start. A setup waits for
    #: each one, since no answer signs one in.
    logins: list[SubscriptionLogin]
    #: Whether the factory requires a browser the workbench lacks. A new workbench takes one when
    #: the hub runs the browser service, and a chosen one has one only if it was created with it.
    browser: bool
    #: The library skills the factory suggests the workbench picks, which a client preselects.
    suggested_picks: list[SkillName] = Field(default_factory=list)


class NewWorkbench(ContractModel):
    """The workbench a line setup creates, built from the recipe its factory requires."""

    name: Annotated[str, Field(min_length=1)]
    #: The git URL its workspace is cloned from. None keeps a plain folder.
    workspace_source: Annotated[str, Field(min_length=1)] | None = None


class LineSetupCommand(ContractModel):
    """Set a factory up on a chosen workbench, or on a new one it creates, under an owning
    instance, in one pass: the answers land on the workbench and the line is set up, or the hub
    refuses the setup, names each wrong or missing answer, and creates neither."""

    model_config = ConfigDict(hide_input_in_errors=True)

    factory: FactoryName
    workbench_id: UUID | None = None
    workbench: NewWorkbench | None = None
    #: None is the home instance.
    owner_id: UUID | None = None
    #: The model its agent steps take when a step names none, as ``provider:model``.
    model: Annotated[str, Field(min_length=1)] | None = None
    #: Its daily budget in US dollars. Off when absent.
    usd_per_day: Annotated[float, Field(gt=0)] | None = None
    #: Secrets for the workbench, by the variable each lands in. They never read back.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)
    #: The hub secret each variable takes and stays linked to, by variable.
    hub_secrets: dict[str, HubSecretName] = Field(default_factory=dict)
    #: Named values for the workbench, by name.
    values: dict[str, SetupValue] = Field(default_factory=dict)
    #: Lists of repository commands for the workbench, by name, each replacing the one it names.
    commands: dict[
        CommandListName,
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]],
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _names_one_workbench(self) -> Self:
        if (self.workbench_id is None) == (self.workbench is None):
            raise ValueError(
                "Choose a workbench or describe a new one: name workbench_id or workbench, "
                "not both."
            )
        return self

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class Line(ContractModel):
    """A factory set up on one workbench under an owning instance."""

    line_id: UUID
    factory: FactoryName
    workbench_id: UUID
    owner_id: UUID
    model: str | None
    usd_per_day: float | None
    #: The owner's routine that runs the line's intake, which a delivery reaches at
    #: ``/lines/<line_id>/signals`` whichever instance owns the line. None when the factory
    #: declares no intake.
    intake: RoutineName | None


class LineSetupResult(ContractModel):
    line: Line
    #: What stores the setup's answers on the workbench, read through `operation.get`: its
    #: creation, or the replacement of its secrets. None when nothing waits.
    operation_id: UUID | None


class LineListCommand(ContractModel):
    pass


class LineListResult(ContractModel):
    #: In the order they were set up.
    lines: list[Line]


class LineGetCommand(ContractModel):
    line_id: UUID


class LineUpdateCommand(ContractModel):
    """Set one line's model and daily budget, replacing both. The result is the line."""

    line_id: UUID
    #: The model its agent steps take when a step names none, as ``provider:model``.
    model: Annotated[str, Field(min_length=1)] | None = None
    #: Its daily budget in US dollars. Off when absent.
    usd_per_day: Annotated[float, Field(gt=0)] | None = None


class LineOwnerSetCommand(ContractModel):
    """Move one line to another owning instance, with its intake routine and the memory marked
    with its workbench. The result is the line.

    Refused while a run of the line is running a step. A change that fails part way leaves all
    three with the old owner. An old owner that keeps another line on the workbench keeps a copy
    of that memory.
    """

    line_id: UUID
    owner_id: UUID


class LineRemoveCommand(ContractModel):
    """Remove one line. Its workbench stays as it is. The result lists the lines left."""

    line_id: UUID


class LineHandInCommand(ContractModel):
    """Hand a work item to a line, which starts a run on its workbench. The result is the run.

    A work item that matches an unfinished run of the line returns that run instead.
    """

    line_id: UUID
    work_item: dict[ValueName, StepValue]


class LineOwnedListCommand(ContractModel):
    """List the lines this instance owns, each with its unfinished runs."""


class OwnedLine(ContractModel):
    line: Line
    #: The name of its workbench.
    workbench: str
    #: Its runs not yet done or cancelled, oldest first.
    runs: list[FactoryRun]


class LineOwnedListResult(ContractModel):
    #: In the order they were set up.
    lines: list[OwnedLine]


class LineIntakeCommand(ContractModel):
    """Run the intake of the line whose intake is this instance's routine, on the line's
    workbench, and hand the line each work item it finds."""

    routine: RoutineName
    #: The delivery the routine's code step received. Empty when a schedule or the user fired it.
    signal: dict[str, JsonValue] = Field(default_factory=dict)


class LineIntakeResult(ContractModel):
    #: The run each work item started or returned, in the order the intake found them.
    runs: list[FactoryRun]


class ContainerOwner(StrEnum):
    """Who manages an existing container now, read from the labels it carries."""

    HUB = "hub"
    OTHER_HUB = "other-hub"
    COMPOSE = "compose"
    UNMANAGED = "unmanaged"


class AdoptionFindingKind(StrEnum):
    """What an adoption preflight found. Each one is a decision the operator has to take."""

    PREVIOUS_MANAGER = "previous-manager"
    LEGACY_RUNTIME = "legacy-runtime"
    UNREACHABLE = "unreachable"
    DUPLICATE_ADOPTION = "duplicate-adoption"
    STORAGE_OWNED = "storage-owned"
    RETAINED_STORAGE = "retained-storage"
    INVALID_INSTANCE = "invalid-instance"
    MANIFEST_ID_TAKEN = "manifest-id-taken"
    RETAINED_IDENTITY = "retained-identity"


class AdoptionFinding(ContractModel):
    """One observation of the preflight. A blocking finding stops the handoff."""

    kind: AdoptionFindingKind
    blocking: bool
    detail: str


class AdoptionHandoff(ContractModel):
    """What the handoff costs and what the operator does first. The hub rewrites no Compose file."""

    downtime: str
    steps: list[str]
    signals: str


class InstanceAdoptPreviewCommand(ContractModel):
    """Preview an adoption. It reads the instance and its container and changes neither."""

    #: The instance directory as the hub sees it. Its storage is read from the container.
    path: Path
    runtime_id: Annotated[str, Field(min_length=1)]
    #: The previous manager no longer recreates or updates this container.
    relinquished: bool = False
    #: A runtime that cannot drain may be interrupted. Never assumed.
    acknowledge_interrupting_stop: bool = False


class InstanceAdoptPreviewResult(ContractModel):
    """What the hub would take over, and what stands in the way of taking it."""

    instance_id: UUID
    manifest_id: str
    persona_name: str | None
    path: Path
    runtime_id: str
    image_id: str
    owner: ContainerOwner
    owner_name: str
    storage: list[StorageItem]
    capabilities: list[Capability]
    handoff: AdoptionHandoff
    findings: list[AdoptionFinding]


class InstanceAdoptCommand(InstanceAdoptPreviewCommand):
    """Take ownership. The preflight runs again here, and a blocking finding stops it."""

    #: Move the public signal path to this instance, so a webhook keeps the URL it was given.
    claim_signals: bool = False


class OperationKind(StrEnum):
    CREATE = "create"
    START = "start"
    STOP = "stop"
    SECRETS = "secrets"
    RECREATE = "recreate"
    ADOPT = "adopt"
    UPDATE = "update"
    REMOVE = "remove"
    RESTORE = "restore"
    DELETE = "delete"
    #: An image preparation. It belongs to no instance.
    PREPARE = "prepare"
    #: A subscription login. It runs beside the instance's other operations, not after them.
    LOGIN = "login"
    #: Setting a hub secret. It belongs to no instance.
    HUB_SECRET = "hub-secret"


class OperationState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class LoginPrompt(ContractModel):
    """Where the user finishes a subscription login, and the one-time code they enter there."""

    url: str
    code: str


class OperationStep(ContractModel):
    """One named stage of a lifecycle operation, in the order the hub ran it."""

    name: str
    state: OperationState
    detail: str
    #: What a login's sign-in step found in the setup container's output.
    prompt: LoginPrompt | None = None


class OperationGetResult(ContractModel):
    operation_id: UUID
    #: None for an operation that belongs to no instance, such as an image preparation.
    instance_id: UUID | None
    kind: OperationKind
    state: OperationState
    detail: str
    steps: list[OperationStep] = Field(default_factory=list)
    #: The instance that asked the hub for the operation. None for one the user started.
    requester: UUID | None = None


class UsageGetCommand(ContractModel):
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None


class TurnUsage(TokenTotals):
    turn_id: UUID
    recap_input_tokens: int
    recap_output_tokens: int
    compaction_input_tokens: int = 0
    compaction_output_tokens: int = 0
    delegated_runs: list[ReportedRun] = Field(default_factory=list)


class ThreadUsage(TokenTotals):
    thread_id: UUID
    turns: list[TurnUsage]
    #: The input tokens of the thread's latest model call. None before its first one.
    context_size: int | None = None
    #: The window of that call's model. None when kinby knows no window for it.
    window: int | None = None


class UsageGetResult(ContractModel):
    threads: list[ThreadUsage]


class StatsBucketSize(StrEnum):
    DAY = "day"
    WEEK = "week"


class TurnClosingKind(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class MemoryCallCounts(ContractModel):
    search: int = 0
    open: int = 0
    remember: int = 0
    forget: int = 0


class DenyCounts(ContractModel):
    policy: int = 0
    user: int = 0


class ToolTime(ContractModel):
    read_ms: int = 0
    write_ms: int = 0


class Navigation(ContractModel):
    read_calls: int = 0
    reads_before_first_write: int = 0
    write_calls: int = 0
    duration_ms: int = 0
    distinct_paths: int = 0
    repeat_opens: int = 0
    tokens_before_first_write: int = 0


class NavigationMeans(ContractModel):
    turns: int = 0
    read_calls: float | None = None
    duration_ms: float | None = None
    tokens_before_first_write: float | None = None
    repeat_opens: float | None = None


class TurnMetrics(TokenTotals):
    thread_id: UUID
    turn_id: UUID
    model: str | None
    prompt_version: PromptVersion | None
    profile_version: ProfileVersion | None = None
    origin: Origin | None
    closing_kind: TurnClosingKind
    #: Whether a completed turn did work. Always work for a failed or interrupted turn.
    outcome: CompletionOutcome = CompletionOutcome.WORK
    started_at: datetime | None
    closed_at: datetime
    duration_seconds: float | None
    recap_input_tokens: int
    recap_output_tokens: int
    #: The part of the turn's tokens that its thread's compactions spent.
    compaction_input_tokens: int = 0
    compaction_output_tokens: int = 0
    cost: float | None = None
    #: The calls the model made, by tool. A script's calls are counted apart.
    tool_calls: dict[str, int]
    #: The calls the turn's scripts made, by tool.
    script_tool_calls: dict[str, int] = Field(default_factory=dict)
    memory_calls: MemoryCallCounts
    memory_consulted: bool
    approvals_requested: int
    denies: DenyCounts = Field(default_factory=DenyCounts)
    tool_duration: ToolTime = Field(default_factory=ToolTime)
    #: The tokens memory tool results added to the turn's context, each counted once.
    memory_tokens: float
    #: Memory's tokens times the model calls that read them again from the cache.
    memory_carried_tokens: float = 0
    #: The carried tokens at the turn model's cache-read rate. None when the model is unpriced.
    memory_carried_cost: float | None = None
    #: Whether memory tokens come from the provider's counts. A turn that returned memory but
    #: recorded no model calls has none to count, and an older core estimated them from characters.
    memory_measured: bool = False
    rating: TurnRated | None
    navigation: Navigation = Field(default_factory=Navigation)
    delegated_runs: list[ReportedRun] = Field(default_factory=list)
    #: The facts and episodes the turn's memory searches and opens returned, each listed once.
    recalled: list[NodeId] = Field(default_factory=list)


class SubscriptionUse(TokenTotals):
    """The delegated runs one subscription usage source paid for, counted and never priced."""

    usage_source: UsageSource
    runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0


class SourceRuns(ContractModel):
    """The delegated runs one subscription usage source made."""

    usage_source: UsageSource
    runs: int


class OriginUse(ContractModel):
    """The turns chat or one routine started, and what they cost and ran.

    A routine is keyed by the name its turns recorded, so a renamed routine has two rows.
    """

    origin: Literal["user", "routine"]
    #: None for chat.
    routine: RoutineName | None
    #: Closed turns other than no-work completions.
    turns: int
    no_work: int
    failed: int
    #: None only when no turn in the row was priced.
    cost: float | None
    runs: list[SourceRuns]


class StatsSummary(TokenTotals):
    completed: int
    failed: int
    interrupted: int
    recap_input_tokens: int
    recap_output_tokens: int
    cost: float | None = None
    tool_calls: dict[str, int]
    memory_calls: MemoryCallCounts
    turns_without_memory: int
    memory_tokens: float = 0
    memory_carried_tokens: float = 0
    #: None only when no turn's carried tokens were priced.
    memory_carried_cost: float | None = None
    #: Turns whose memory tokens were not measured, so a range with some does not compare.
    memory_estimated_turns: int = 0
    approvals_requested: int
    denies: DenyCounts = Field(default_factory=DenyCounts)
    tool_duration: ToolTime = Field(default_factory=ToolTime)
    mean_duration_seconds: float | None
    good_ratings: int
    bad_ratings: int
    navigation: NavigationMeans = Field(default_factory=NavigationMeans)
    subscriptions: list[SubscriptionUse]
    #: Chat first, then each routine by name.
    origins: list[OriginUse]


class StatsBucket(StatsSummary):
    start: date


class ModelCallMismatch(ContractModel):
    thread_id: UUID
    turn_id: UUID


class StatsGetCommand(ContractModel):
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    by: StatsBucketSize = StatsBucketSize.DAY
    #: Whether the result holds each turn's record, which grows with every turn in the range.
    records: bool = False


class PlanUse(ContractModel):
    """The runs a subscription usage source made in one plan window, up to now."""

    usage_source: UsageSource
    duration_seconds: int
    runs: int


class PlanLimit(ContractModel):
    """A subscription usage source whose plan stopped a delegated run, until its window resets."""

    usage_source: UsageSource
    resets_at: AwareDatetime


class ApiUse(TokenTotals):
    """The model calls the API usage source paid for, priced where the model is known."""

    cost: float | None = None


class RunTokens(ContractModel):
    """One factory run's tokens in this instance: its agent steps' turns and its recap, priced,
    and its client steps' delegated runs, counted per subscription usage source."""

    run_id: UUID
    api: ApiUse
    subscriptions: list[SubscriptionUse]
    #: Whether an agent step's turn, a coding session or a workbench step recalled a fact for
    #: the run here.
    recalled_fact: bool = False


class RunTotals(ContractModel):
    """Factory runs with tokens in a range, their input and output tokens across every usage
    source, and their API cost."""

    runs: int
    tokens: int
    cost: float | None


class LiveFact(ContractModel):
    """A fact no tombstone hides."""

    node: NodeId
    #: The day it was learned.
    date: date
    description: str


class RecallWeek(ContractModel):
    """Work and facts in one UTC week, which starts on Monday."""

    start: date
    work: int
    #: The week's work that recalled a fact.
    recalled: int
    #: Live facts learned by the week's end.
    facts: int
    #: Of those, the ones no work had recalled by the week's end.
    never_recalled: int


class WorkRecall(ContractModel):
    """Whether work uses memory. Work is every turn and factory run but a dreaming stage's turns,
    and a factory run counts once, in the week of its first event in this instance."""

    work: int
    #: The range's work that recalled a fact.
    recalled: int
    #: Live facts, whatever the range.
    facts: int
    #: The live facts no work had recalled by the range's end, newest first.
    never_recalled: list[LiveFact]
    #: Every week of the range, oldest first.
    weeks: list[RecallWeek]
    #: Of the work, the instance's own turns, chat and routines. The rest is factory runs. 0 from
    #: a core older than the split.
    turns: int = 0
    #: Of the instance's own turns, the ones that recalled a fact.
    turns_recalled: int = 0


class StatsGetResult(ContractModel):
    #: Each turn closed in the range, when the command asks for records. Empty otherwise.
    records: list[TurnMetrics]
    buckets: list[StatsBucket]
    total: StatsSummary
    #: Each subscription's runs in its 5-hour and 7-day windows, whatever the range.
    plan_use: list[PlanUse]
    limits: list[PlanLimit]
    unpriced_models: list[str]
    warnings: list[ModelCallMismatch] = Field(default_factory=list)
    #: Each factory run with tokens in the range. None from a core older than run usage.
    runs: list[RunTokens] | None = None
    #: None from a core older than the recall share.
    recall: WorkRecall | None = None


class StatsSummaryResult(ContractModel):
    """Usage across the hub's running instances, read live from each one and stored nowhere.

    A total leaves out every instance in ``skipped``, ``unreachable``, or ``outdated``.
    """

    #: Each counted instance's buckets, by hub instance ID.
    buckets: dict[UUID, list[StatsBucket]]
    api: ApiUse
    subscriptions: list[SubscriptionUse]
    #: Each subscription's runs per plan window, summed across instances.
    plan_use: list[PlanUse]
    #: The latest reset per subscription usage source, across instances.
    limits: list[PlanLimit]
    #: Each counted instance's factory runs, by hub instance ID.
    runs: dict[UUID, RunTotals]
    #: A run whose steps ran in more than one instance counts once.
    run_total: RunTotals
    #: Instances not running, so not asked.
    skipped: list[UUID]
    #: Running instances that failed to answer, or did not answer in time.
    unreachable: list[UUID]
    #: Running instances on an older core, whose answer this hub cannot read.
    outdated: list[UUID]


class StatsRunsCommand(ContractModel):
    """The run usage of the factory runs one instance handed in, or one line holds, created in the
    range."""

    instance_id: UUID | None = None
    line_id: UUID | None = None
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None

    @model_validator(mode="after")
    def _names_an_instance_or_a_line(self) -> Self:
        if (self.instance_id is None) == (self.line_id is None):
            raise ValueError("Name either an instance or a line.")
        return self


class StepAttempts(ContractModel):
    step: StepId
    attempts: int


class RunUsage(ContractModel):
    """One factory run's cost and rework, read from the hub and its instances, stored nowhere."""

    run: FactoryRun
    #: Input and output tokens across every usage source.
    tokens: int
    api: ApiUse
    subscriptions: list[SubscriptionUse]
    #: In the order the run first reached each step.
    attempts: list[StepAttempts]
    #: Failed attempts tried again, and attempts that sent the work back, by the tally rules.
    retries: int
    send_backs: int
    #: From creation to done or cancelled. None until the run ends.
    duration_seconds: float | None
    #: Whether the run recalled a fact in any instance.
    recalled_fact: bool


class RunWeek(ContractModel):
    """The medians of the runs created in one UTC week, which starts on Monday."""

    start: date
    runs: int
    tokens: float
    attempts: float
    #: None when no run of the week has ended.
    duration_seconds: float | None


class StatsRunsResult(ContractModel):
    """Tokens leave out every instance in ``skipped``, ``unreachable``, or ``outdated``."""

    #: Oldest first.
    runs: list[RunUsage]
    #: Oldest first, only weeks with runs.
    weeks: list[RunWeek]
    skipped: list[UUID]
    unreachable: list[UUID]
    outdated: list[UUID]


class RoutineListCommand(ContractModel):
    pass


class RoutinePayload(ContractModel):
    body: str
    content_type: Literal["application/json", "text/plain"]


class RoutineRunCommand(ContractModel):
    name: RoutineName
    payload: RoutinePayload | None = None


class RoutineRunOutcome(StrEnum):
    RUNNING = "running"
    PARKED = "parked"
    WORK = "work"
    NO_WORK = "no-work"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class RoutineLastRun(ContractModel):
    thread_id: UUID
    turn_id: UUID
    started_at: datetime
    outcome: RoutineRunOutcome
    first_line: str = ""


class SignalSummary(ContractModel):
    path: str
    auth: SignalAuth


class RoutineSummary(ContractModel):
    name: RoutineName
    description: str
    schedule: CronSchedule | None
    enabled: bool
    mode: PermissionMode
    failure_count: int = 0
    last_failure: str | None = None
    notices: list[RoutineNotice] = Field(default_factory=list)
    last_run: RoutineLastRun | None
    next_run: datetime | None
    signal: SignalSummary | None = None
    pending: int
    #: The tool the routine runs before its model, if any, which its page can grant it (ADR 0119).
    code_step: ToolName | None = None


class RoutineListResult(ContractModel):
    routines: list[RoutineSummary]
    warnings: tuple[Warning, ...]


#: A positive duration of days, hours, minutes and seconds, in that order: ``30m``, ``1h30m``.
ReminderDelay = NewType("ReminderDelay", str)


class ReminderStatus(StrEnum):
    PENDING = "pending"
    FIRED = "fired"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ReminderTurnOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ReminderListCommand(ContractModel):
    #: Whether fired, cancelled and failed reminders are listed too.
    closed: bool = False


class ReminderCreateCommand(ContractModel):
    prompt: Annotated[str, Field(min_length=1)]
    title: Annotated[str, Field(min_length=1)] | None = None
    #: How long from now it comes due. Give it or ``at``.
    delay: ReminderDelay | None = None
    #: When it comes due. Without an offset, a local time in ``timezone``.
    at: datetime | None = None
    #: The IANA time zone a local ``at`` reads in and the reminder shows in. Defaults to the
    #: instance's routines time zone.
    timezone: str | None = None
    #: The thread it wakes in. None opens a fresh one.
    thread_id: UUID | None = None

    @model_validator(mode="after")
    def _one_time(self) -> Self:
        if (self.delay is None) == (self.at is None):
            raise ValueError("Give the reminder a delay or an at, not both.")
        return self

    @property
    def when(self) -> ReminderDelay | datetime:
        """The delay or the at, whichever the command gives."""
        if self.delay is not None:
            return self.delay
        assert self.at is not None
        return self.at


class ReminderUpdateCommand(ContractModel):
    """Changes a pending reminder. What it leaves out stays as it was."""

    id: UUID
    prompt: Annotated[str, Field(min_length=1)] | None = None
    title: Annotated[str, Field(min_length=1)] | None = None
    delay: ReminderDelay | None = None
    at: datetime | None = None
    #: The IANA time zone a new local ``at`` reads in and the reminder shows in from then on.
    #: Defaults to the instance's routines time zone, as on create.
    timezone: str | None = None

    @model_validator(mode="after")
    def _one_time(self) -> Self:
        if self.delay is not None and self.at is not None:
            raise ValueError("Give the reminder a delay or an at, not both.")
        if self.timezone is not None and self.delay is None and self.at is None:
            raise ValueError("A timezone changes only with a new delay or at.")
        return self

    @property
    def when(self) -> ReminderDelay | datetime | None:
        """The new delay or at, or None to keep the reminder's time."""
        return self.at if self.delay is None else self.delay


class ReminderCancelCommand(ContractModel):
    id: UUID


class ReminderSummary(ContractModel):
    id: UUID
    prompt: str
    title: str | None
    #: The thread it wakes in. None opens a fresh one.
    thread_id: UUID | None
    due_at: datetime
    #: ``due_at`` in ``timezone``, with its offset.
    local_due_at: datetime
    timezone: str
    created_at: datetime
    status: ReminderStatus
    fired_at: datetime | None = None
    fired_thread_id: UUID | None = None
    fired_turn_id: UUID | None = None
    failure_reason: str | None = None
    #: How its turn closed, read from the turn's events. None until it closes.
    outcome: ReminderTurnOutcome | None = None
    completed_at: datetime | None = None


class ReminderListResult(ContractModel):
    #: The soonest due first.
    reminders: list[ReminderSummary]


#: The sha256 hex of a config file's bytes on disk. A missing file hashes as empty bytes.
FileHash = NewType("FileHash", str)
#: A config file's path in the instance directory, such as ``SYSTEM.md`` or ``routines/news``.
ConfigFile = NewType("ConfigFile", str)


class PromptName(StrEnum):
    BEHAVIOR = "behavior"
    RECAP = "recap"


class PromptGetCommand(ContractModel):
    name: PromptName


class PromptSetCommand(ContractModel):
    name: PromptName
    content: str
    #: The hash the client read. The write is refused as STALE when the file changed since.
    hash: FileHash


class PromptResult(ContractModel):
    content: str
    hash: FileHash
    #: True when the instance has no file and ``content`` is the text kinby ships.
    default: bool


#: A regex the gate matches against a Bash command.
BashPattern = NewType("BashPattern", str)


class DenyPattern(ContractModel):
    pattern: BashPattern
    #: True for a pattern kinby ships. It always applies, and a client shows it locked.
    shipped: bool


class BashPermissions(ContractModel):
    #: The shipped deny patterns first, then the instance's own.
    deny: list[DenyPattern]
    ask: list[BashPattern]


class OwnBashPatterns(ContractModel):
    #: Only the instance's own deny patterns. The shipped ones apply without being sent.
    deny: list[BashPattern]
    ask: list[BashPattern]


class PermissionsGetCommand(ContractModel):
    pass


class PermissionsSetCommand(ContractModel):
    mode: PermissionMode
    ceiling: PermissionMode
    #: The tools with a rule of their own. Every other tool follows the mode.
    tools: dict[str, GateAction]
    bash: OwnBashPatterns
    #: The hash the client read. The write is refused as STALE when the file changed since.
    hash: FileHash


class PermissionsResult(ContractModel):
    #: The mode a new thread starts in.
    mode: PermissionMode
    ceiling: PermissionMode
    #: The tools with a rule of their own. Every other tool follows the mode.
    tools: dict[str, GateAction]
    bash: BashPermissions
    hash: FileHash


class ConfigActor(StrEnum):
    APP = "app"
    AGENT = "agent"
    FAILURE_POLICY = "failure_policy"


class ConfigChange(ContractModel):
    """One recorded edit to the instance's configuration."""

    at: AwareDatetime
    file: ConfigFile
    actor: ConfigActor
    #: The thread and turn the change was made in, when it was made in one.
    thread_id: UUID | None = None
    turn_id: UUID | None = None
    #: A unified diff from the content before the change to the content after it.
    diff: str
    #: The hash of what the change left on disk, as the file's read returns it. Null when the
    #: change left nothing there, or when the log predates the field.
    hash: FileHash | None = None


class ConfigHistoryCommand(ContractModel):
    #: Only the changes to this file. Every file's changes when absent.
    file: ConfigFile | None = None
    limit: int = Field(ge=1)


class ConfigHistoryResult(ContractModel):
    #: Newest first.
    changes: list[ConfigChange]


class RoutineReadCommand(ContractModel):
    name: RoutineName


class RoutineFile(ContractModel):
    name: RoutineName
    #: The routine's ``ROUTINE.md``.
    content: str
    #: The sha256 over the sorted (relative path, bytes) pairs of the routine's directory.
    hash: FileHash


class RoutineWriteCommand(ContractModel):
    name: RoutineName
    content: str
    #: The hash the client read, or null to create a routine that does not exist yet.
    hash: FileHash | None


class RoutineSetEnabledCommand(ContractModel):
    name: RoutineName
    enabled: bool


class RoutineDeleteCommand(ContractModel):
    name: RoutineName
    hash: FileHash


class RoutineDeleteResult(ContractModel):
    pass


class RoutineRenameCommand(ContractModel):
    name: RoutineName
    #: The routine's new name, and so its new directory and signal path.
    new_name: RoutineName
    hash: FileHash


class RoutineGrant(ContractModel):
    """The user's standing allow for one tool in one routine's turns, whatever its arguments."""

    routine: RoutineName
    tool: ToolName
    granted_at: datetime
    #: The approval the user answered with "always allow in this routine", or None for a code
    #: step the user granted from the routine's page (ADR 0119).
    approval_id: UUID | None


class RoutineGrantListCommand(ContractModel):
    name: RoutineName


class RoutineGrantAddCommand(ContractModel):
    name: RoutineName
    #: The routine's own code step, the one tool a routine is granted without an approval.
    tool: ToolName


class RoutineGrantRevokeCommand(ContractModel):
    name: RoutineName
    tool: ToolName


class RoutineGrantListResult(ContractModel):
    grants: list[RoutineGrant]


class RecapPolicy(StrEnum):
    """When kinby writes a model-assisted recap."""

    EVERY_TURN = "every-turn"
    TRACE_ONLY = "off"


class FeedbackPolicy(StrEnum):
    """When kinby asks the user to rate a completed turn."""

    EVERY_TURN = "every-turn"
    OFF = "off"


class ManifestModels(ContractModel):
    #: Each model as ``provider:model``. The recap model is the main one when absent.
    main: str
    recap: str | None
    embed: str | None


class ManifestBudgets(ContractModel):
    #: Each limit is off when absent.
    steps: int | None
    tokens: int | None
    seconds: float | None
    usd_per_day: float | None


class ManifestRoutines(ContractModel):
    #: The IANA time zone routine schedules read in.
    timezone: str


class SearchBackend(StrEnum):
    """The one service an instance sends its web searches to."""

    BRAVE = "brave"
    TAVILY = "tavily"
    EXA = "exa"
    SEARXNG = "searxng"

    @property
    def key_variable(self) -> str:
        """Where the instance holds the backend's key. SearXNG runs on the user's own server,
        so its variable holds that server's URL instead."""
        if self is SearchBackend.SEARXNG:
            return "SEARXNG_URL"
        return f"{self.upper()}_API_KEY"


class ManifestTools(ContractModel):
    #: Whether kinby's default tools, such as bash and the file tools, are on.
    defaults: bool
    bash_timeout_seconds: int


class ManifestMemory(ContractModel):
    recap: RecapPolicy


class ManifestFeedback(ContractModel):
    ask: FeedbackPolicy


class ManifestCompaction(ContractModel):
    #: Whether a thread compacts on its own at the start of a turn, once past the trigger.
    automatic: bool
    #: The compaction trigger, in tokens.
    trigger: int


class ManifestValues(ContractModel):
    """The fields of ``kinby.toml`` a client may change. The hub owns the rest."""

    persona_name: str | None
    models: ManifestModels
    budgets: ManifestBudgets
    routines: ManifestRoutines
    tools: ManifestTools
    memory: ManifestMemory
    feedback: ManifestFeedback
    compaction: ManifestCompaction


class PriceSource(StrEnum):
    SHIPPED = "shipped"
    MANIFEST = "manifest"


class ModelChoice(ContractModel):
    """A model the budget can count, because kinby ships its price or the manifest sets one."""

    model: str
    priced_from: PriceSource
    #: Whether ``<PROVIDER>_API_KEY`` is set in the instance's environment.
    key_set: bool


class ManifestGetCommand(ContractModel):
    pass


class ManifestResult(ContractModel):
    values: ManifestValues
    model_choices: list[ModelChoice]
    hash: FileHash


class NewModelPrice(ContractModel):
    #: Dollars per million tokens.
    input: float
    output: float


class ManifestSetCommand(ContractModel):
    values: ManifestValues
    #: Prices to write as ``[prices."provider:model"]`` entries, by model.
    prices: dict[str, NewModelPrice] = Field(default_factory=dict)
    #: The hash the client read. The write is refused as STALE when the file changed since.
    hash: FileHash


SkillName = NewType("SkillName", str)


class SkillTier(StrEnum):
    """Where a skill comes from, in the order the model looks for it."""

    INSTANCE = "instance"
    KINBY = "kinby"
    WORKSPACE = "workspace"


class SkillListCommand(ContractModel):
    pass


class SkillSummary(ContractModel):
    name: SkillName
    tier: SkillTier
    description: str
    #: The tier of the skill that hides this one, when a higher tier has one by this name.
    shadowed_by: SkillTier | None


class SkillListResult(ContractModel):
    #: By name, and each name's skills in tier order, so the one the model reads comes first.
    skills: list[SkillSummary]
    warnings: tuple[Warning, ...]


class SkillReadCommand(ContractModel):
    name: SkillName
    tier: SkillTier


class SkillResult(ContractModel):
    #: The skill's ``SKILL.md``.
    content: str
    #: The skill directory's other files, by their path in it.
    files: list[str]
    #: The hash of the skill directory: every file's path and bytes.
    hash: FileHash


class SkillWriteCommand(ContractModel):
    """Write the instance copy's ``SKILL.md``, creating the skill when ``hash`` is null."""

    name: SkillName
    content: str
    hash: FileHash | None


class SkillCustomizeCommand(ContractModel):
    """Copy the skill the model reads into the instance, where it can be edited."""

    name: SkillName


class SkillDeleteCommand(ContractModel):
    """Delete the instance copy, so the skill it hid, if any, applies again."""

    name: SkillName
    hash: FileHash


class ToolRule(StrEnum):
    """What the gate does with a tool: its own rule in permissions.toml, or the mode's."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"
    MODE = "mode"


class ToolListCommand(ContractModel):
    pass


class ToolSummary(ContractModel):
    name: str
    #: ``core``, the distribution and version that ship it, or the instance file that defines it.
    source: str
    write: bool
    rule: ToolRule


class ToolListResult(ContractModel):
    #: By name.
    tools: list[ToolSummary]
    warnings: tuple[Warning, ...]


class ToolReadOnlySetCommand(ContractModel):
    """Mark an authored tool read-only, so the gate lets it run as a read, or unmark it."""

    name: ToolName
    read_only: bool


class NodeKind(StrEnum):
    FACT = "fact"
    EPISODE = "episode"


class NodeSource(StrEnum):
    """Where a knowledge graph node came from. The instance derives it from the node's file."""

    #: A fact the agent remembered in a thread.
    AGENT = "agent"
    #: An episode the recap wrote after a turn.
    RECAP = "recap"
    #: A fact the user added from a client.
    USER = "user"


class MemoryListCommand(ContractModel):
    #: Every term is a case-insensitive substring of the description or a subject, as in recall.
    #: Empty matches every node.
    query: str = ""
    kind: NodeKind | None = None
    #: One subject, matched exactly and case-insensitively.
    subject: str | None = None
    #: Inclusive.
    after: date | None = None
    #: Inclusive.
    before: date | None = None
    #: The last node of the previous page. The next page holds the matches that sort below it.
    cursor: NodeId | None = None
    limit: int = Field(default=50, ge=1, le=200)


class NodeSummary(ContractModel):
    node: NodeId
    kind: NodeKind
    date: date
    description: str
    subjects: list[str]
    source: NodeSource
    #: A fact every instance turn's context holds as far as the budget lets. False on an episode.
    standing: bool = False
    #: The user's own words a fact stands on. Null when the fact has none.
    quote: str | None = None
    #: The user set or cleared the standing mark, which the agent and dreaming then leave alone.
    marked_by_hand: bool = False
    #: A standing fact the budget leaves out of the turns' context. A search still finds it.
    left_out: bool = False


class MemoryListResult(ContractModel):
    #: Newest first, by date and then node.
    items: list[NodeSummary]
    #: What the next page starts below, or null on the last page.
    cursor: NodeId | None


class MemorySearchCommand(ContractModel):
    """Search the knowledge graph as the agent's memory search does."""

    #: Nodes holding more of its terms come first. One with no terms matches every node.
    query: str
    #: Inclusive. Without a date bound only facts match, and episodes only when no fact does.
    after: date | None = None
    #: Inclusive.
    before: date | None = None
    #: Match only the nodes marked with this workbench and the unmarked. Null matches any mark.
    workbench: str | None = None
    #: The factory run whose step searches. The nodes found are recorded as recalled under it.
    run_id: UUID | None = None
    step: StepId | None = None
    attempt: int | None = None


class MemorySearchHit(ContractModel):
    node: NodeId
    date: date
    description: str


class MemorySearchResult(ContractModel):
    #: Best match first.
    hits: list[MemorySearchHit]


class MemoryOpenCommand(ContractModel):
    node: NodeId
    #: Refuse a node marked with another workbench. Null opens a node with any mark.
    workbench: str | None = None
    #: The factory run whose step opens the node. The node is recorded as recalled under it.
    run_id: UUID | None = None
    step: StepId | None = None
    attempt: int | None = None


class MemoryOpenResult(NodeSummary):
    body: str
    #: The thread the node was learned or recapped in. Null for a fact the user added, and for
    #: an episode of a factory run.
    thread: UUID | None
    #: The recapped turn. Null for a fact, and for an episode of a factory run.
    turn: UUID | None
    #: The recapped factory run. Null for a fact, and for an episode of a turn.
    run: UUID | None
    #: The episode's tool path. Null for a fact.
    tools: list[str] | None


class MemoryAddCommand(ContractModel):
    #: Must not be blank. Leading and trailing whitespace is dropped.
    description: str
    subjects: list[str]
    body: str


class MemoryCorrectCommand(MemoryAddCommand):
    #: The fact the correction replaces. It is tombstoned once the new fact is written.
    node: NodeId


class MemoryWriteResult(ContractModel):
    #: The fact written.
    node: NodeId


class MemoryStandingSetCommand(ContractModel):
    """Mark a fact standing, or clear the mark, by hand."""

    node: NodeId
    standing: bool


class MemoryForgetCommand(ContractModel):
    node: NodeId


class MemoryForgetResult(ContractModel):
    pass


class ProfileGetCommand(ContractModel):
    pass


class ProfileSetCommand(ContractModel):
    text: str
    #: The hash the client read. The write is refused as STALE when the file changed since.
    hash: FileHash


class ProfileResult(ContractModel):
    #: ``memory/profile.md``, which goes into every prompt. Empty when there is no file.
    text: str
    hash: FileHash
    #: About how many tokens the text takes in a prompt: a quarter of its characters, rounded up.
    tokens: int


class FactorySource(StrEnum):
    """Where the factory the hub serves under a name comes from."""

    #: The hub's own factories directory: one written over the contract, or a customized copy.
    HUB = "hub"
    #: kinby's source. Read-only on the hub; an edit copies it into the hub's factories.
    SHIPPED = "shipped"


class FactoryListCommand(ContractModel):
    pass


class FactorySummary(ContractModel):
    name: FactoryName
    source: FactorySource
    #: The factory's current version. None for a shipped factory the hub never copied in.
    version: GitCommit | None


class FactoryListResult(ContractModel):
    #: By name. A hub factory hides the shipped factory it customizes.
    factories: list[FactorySummary]


class FactoryGetCommand(ContractModel):
    name: FactoryName


class FactoryResult(ContractModel):
    name: FactoryName
    source: FactorySource
    #: Every file of the factory's folder, by its path in the folder.
    files: dict[str, str]
    #: The hash of the factory's folder: every file's path and bytes.
    hash: FileHash
    #: The factory's current version. None for a shipped factory the hub never copied in.
    version: GitCommit | None
    #: The file of the folder that declares each of its checks and tools, by name.
    declared_in: dict[str, str]
    #: Whether the factory is the hub's copy of a shipped factory, with files that differ from
    #: kinby's.
    differs_from_shipped: bool
    #: Whether kinby ships changes the hub's copy lacks, which conflicted with the user's or failed
    #: the factory check.
    shipped_update_waiting: bool
    #: The steps of the hub's copy whose entry or prompt differs from kinby's version of the step,
    #: in the factory's order. Each can be reset to kinby's.
    differing_steps: list[StepId]


class FactoryCheckCommand(ContractModel):
    name: FactoryName


class FactoryCheckResult(ContractModel):
    #: One message per problem the factory check found. Empty when the factory passes.
    problems: list[str]


class FactoryEditCommand(ContractModel):
    """Write files of a factory's folder at once. The hub keeps them only if the check passes.

    A shipped factory is never written: the edit lands on its copy in the hub's factories.
    """

    name: FactoryName
    #: The content of each file to write, by its path in the factory's folder.
    files: dict[str, str]
    #: The hash the client read, or null to create a factory no source has yet.
    hash: FileHash | None


class FactoryStepSaveCommand(ContractModel):
    """Save one step of a factory, its prompt and its hook, as one version. The hub keeps the rest
    of the factory file as it was, comments included, and keeps the save only if the check passes.
    """

    name: FactoryName
    #: The step's entry in the factory file. Its id names the step it replaces.
    step: dict[str, JsonValue]
    #: The text of the step's prompt file. None leaves the file as it is.
    prompt: str | None = None
    #: The text of the file that declares the step's check, or a code step's tool. None leaves the
    #: file as it is.
    hook: str | None = None
    #: The hash the client read.
    hash: FileHash


class FactoryStepAddCommand(ContractModel):
    """Add one step to a factory right after another, with its new prompt, as one version. The
    steps already there keep their places, and the hub keeps the add only if the check passes."""

    name: FactoryName
    #: The step the new one follows.
    after: StepId
    #: The new step's entry in the factory file.
    step: dict[str, JsonValue]
    #: The text of the new step's prompt file, which must not exist yet. None writes no prompt.
    prompt: str | None = None
    #: The hash the client read.
    hash: FileHash


class FactoryStepOffSetCommand(ContractModel):
    """Turn one step of a factory off, so its runs pass over it, or back on, as one version. The
    check refuses turning off a step another step that's on needs."""

    name: FactoryName
    step: StepId
    off: bool
    #: The hash the client read.
    hash: FileHash


#: A step write the owner of a line on the factory can ask for from chat.
type FactoryStepChange = FactoryStepSaveCommand | FactoryStepAddCommand | FactoryStepOffSetCommand


class FactoryStepDeleteCommand(ContractModel):
    """Delete one off step of a factory, as one version, with its prompt file unless another step
    uses it."""

    name: FactoryName
    step: StepId
    #: The hash the client read.
    hash: FileHash


class FactoryStepResetCommand(ContractModel):
    """Make one step of the hub's copy of a shipped factory kinby's version of it, its entry and its
    prompt, as one version, if the check passes."""

    name: FactoryName
    step: StepId
    #: The hash the client read.
    hash: FileHash


class FactoryChangeOperation(StrEnum):
    """A step-sized change the owner of a line asks for from chat, each one of the step writes."""

    #: factory.step.save's.
    STEP_SAVE = "step_save"
    #: factory.step.add's.
    STEP_ADD = "step_add"
    #: factory.step.off.set's.
    STEP_OFF_SET = "step_off_set"


class FactoryChangePreviewCommand(ContractModel):
    """Show a step-sized change to a factory a line of the instance is on, as its approval shows
    it, without making it."""

    operation: FactoryChangeOperation
    #: The command of the operation's step write, such as ``{"name": "tickets", "step": "review",
    #: "off": true, "hash": "..."}`` for step_off_set.
    arguments: dict[str, JsonValue]


class FactoryChangePreview(ContractModel):
    #: What the change does to the factory's files, as a unified diff.
    diff: str
    #: Each line on the factory, whose runs the change reaches, by its workbench and its owner,
    #: such as "cec-backend, owned by alice".
    lines: list[str]


class FactoryChangeCommand(FactoryChangePreviewCommand):
    """Make a step-sized change to a factory a line of the instance is on, as a chat version,
    once the hub saw the user approve the change_factory call that asks for it."""

    approval_id: UUID


class FactoryRemoveCommand(ContractModel):
    """Delete one of the hub's own factories. The result lists the factories left."""

    name: FactoryName


class FactoryVersionSource(StrEnum):
    """Where a factory version came from."""

    #: A save from the web app, or a ``factory.edit``.
    WEB = "web"
    #: A change the owner of a line on the factory asked for from chat, and the user approved.
    CHAT = "chat"
    #: A change made by hand in the factory's folder, which the hub took in when it next read it.
    BY_HAND = "by_hand"
    #: A revert to an earlier version.
    REVERT = "revert"
    #: The version kinby ships: copied in before the first edit of a shipped factory, or a reset
    #: to it.
    SHIPPED = "shipped"
    #: kinby's later version of a shipped factory the user changed, merged into the user's.
    SHIPPED_UPDATE = "shipped_update"


class FactoryVersion(ContractModel):
    """One saved state of a factory: a commit in the hub's factories repository."""

    version: GitCommit
    time: AwareDatetime
    source: FactoryVersionSource
    #: The steps whose entry in ``factory.yaml`` or whose prompt it changed, in the factory's
    #: order, then the ones it removed.
    steps: list[StepId]


class FactoryVersionListCommand(ContractModel):
    name: FactoryName


class FactoryVersionListResult(ContractModel):
    #: Newest first. Empty for a shipped factory the hub never copied in.
    versions: list[FactoryVersion]


class FactoryVersionDiffCommand(ContractModel):
    name: FactoryName
    version: GitCommit


class FactoryVersionDiff(ContractModel):
    #: What the version changed, as a unified diff of paths in the factory's folder.
    diff: str


class FactoryRevertCommand(ContractModel):
    """Make the factory's files those of an earlier version, as a new version."""

    name: FactoryName
    version: GitCommit


class FactoryResetCommand(ContractModel):
    """Make a shipped factory's files the ones kinby ships, as a new version."""

    name: FactoryName


class LibraryKind(StrEnum):
    FACTORY = "factory"
    MCP_SERVER = "mcp_server"
    SKILL = "skill"


class LibrarySource(StrEnum):
    """Where a library entry came from."""

    #: kinby ships it, and the hub copied or serves it.
    SHIPPED = "shipped"
    #: The user wrote it on the hub.
    WRITTEN = "written"
    #: The user added it from a git repository, at a commit.
    GIT = "git"


#: A full commit hash.
type GitCommit = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


class GitSource(ContractModel):
    """Where in which repository a library entry from git came from, as a Claude Code marketplace
    entry's git source records it."""

    url: str
    #: The entry's folder in the repository, ``.`` for its root.
    path: str
    #: The branch or tag the address named. None is the repository's default branch.
    ref: str | None
    commit: GitCommit


class LibraryListCommand(ContractModel):
    pass


class LibraryEntry(ContractModel):
    kind: LibraryKind
    name: str
    #: A skill's, from its ``SKILL.md``. A factory declares none.
    description: str | None
    source: LibrarySource
    #: Where an entry from git came from. None for any other entry.
    git: GitSource | None = None
    #: A shipped or git skill the user changed since it landed. A written skill is the user's own,
    #: and never counts as edited.
    edited: bool = False
    #: A shipped skill this kinby ships a newer version of. A git skill's newer commit shows only
    #: on a check, which reads its remote.
    newer: bool = False


class LibraryListResult(ContractModel):
    #: By kind, then by name.
    entries: list[LibraryEntry]


class LibrarySkillReadCommand(ContractModel):
    name: SkillName


class LibrarySkillFileReadCommand(ContractModel):
    """Read one of a library skill's other files, by its path as ``SkillResult.files`` lists it."""

    name: SkillName
    path: str


class SkillFileResult(ContractModel):
    path: str
    #: The file's UTF-8 text.
    content: str


class LibrarySkillWriteCommand(ContractModel):
    """Write a library skill's ``SKILL.md``, creating the skill when ``hash`` is null."""

    name: SkillName
    content: str
    hash: FileHash | None


class LibrarySkillDeleteCommand(ContractModel):
    """Delete a skill from the library. Every instance that picked it keeps its copy."""

    name: SkillName
    hash: FileHash


class LibrarySkillCheckCommand(ContractModel):
    """Look for a newer version of a shipped or git skill, and change nothing. A git skill's ref
    is read from its remote."""

    name: SkillName


class NewerVersion(ContractModel):
    #: The commit a git skill's ref names now. None for a shipped skill, whose newer version is
    #: the one this kinby ships.
    commit: GitCommit | None
    #: The library folder's hash, which the diff starts from.
    hash: FileHash
    #: From the library's files to the newer version's, as a unified diff.
    diff: str


class LibrarySkillCheckResult(ContractModel):
    #: None when the skill is current, or was written on the hub.
    newer: NewerVersion | None


class LibrarySkillMoveCommand(ContractModel):
    """Move a library skill to the newer version a check showed. No instance changes."""

    name: SkillName
    #: The hash the check showed. STALE when the folder changed since.
    hash: FileHash
    #: The commit the check showed for a git skill, which lands even when the ref has moved
    #: since. None for a shipped skill.
    commit: GitCommit | None
    #: Replace a skill the user edited since it landed. Without it, the hub refuses one.
    overwrite: bool = False


class LibraryGitPreviewCommand(ContractModel):
    """Show the skills a git repository holds, and change nothing."""

    #: In the ``skills`` CLI's syntax: ``owner/repo``, ``owner/repo/path`` or a URL, each with an
    #: optional ``#ref``.
    address: str


class PreviewedSkill(ContractModel):
    name: SkillName
    #: Its folder in the repository, ``.`` for the root.
    path: str
    #: Its ``SKILL.md``.
    content: str
    #: Its other files, by their path in it.
    files: list[str]


class LibraryGitPreviewResult(ContractModel):
    url: str
    #: None is the repository's default branch.
    ref: str | None
    #: What the ref resolved to.
    commit: GitCommit
    #: By name.
    skills: list[PreviewedSkill]


class LibraryGitAddCommand(ContractModel):
    """Add skills a preview showed to the library."""

    #: The address the preview read.
    address: str
    #: The commit the preview resolved. It lands even when the ref has moved since.
    commit: GitCommit
    skills: list[SkillName] = Field(min_length=1)


class LibraryGitAddResult(ContractModel):
    #: The entries added, by name.
    entries: list[LibraryEntry]


#: No underscore, so a tool named ``<server>__<tool>`` splits back into its server and tool.
type McpServerName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]

_HIJACKING_VARIABLES = frozenset({"PATH", "HOME", "SHELL", "IFS", "ENV", "BASH_ENV"})
_HIJACKING_PREFIXES = ("LD_", "DYLD_", "PYTHON", "UV_", "PIP_", "NODE_", "NPM_")


def _harmless(name: str) -> str:
    if name.upper() in _HIJACKING_VARIABLES or name.upper().startswith(_HIJACKING_PREFIXES):
        raise ValueError(f"{name} could hijack the server's process, so no server declares it.")
    return name


#: A variable in the instance's ``.env``.
type EnvVariable = Annotated[
    str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$"), AfterValidator(_harmless)
]


def _launcher(command: str) -> str:
    if command not in ("uvx", "npx"):
        raise ValueError(f"kinby runs a local server with uvx or npx only, not {command}.")
    return command


def _package_first(args: list[str]) -> list[str]:
    if not args or not re.fullmatch(r"[^-\s$]\S*", args[0]):
        raise ValueError(
            "The first argument is the package the command runs, never an option or a variable, "
            "which the command would take as its own."
        )
    return args


class McpHttpEntry(ContractModel):
    """A remote server, reached at its URL over Streamable HTTP."""

    type: Literal["http"] = "http"
    url: Annotated[str, Field(pattern=r"^(https?://|\$\{)\S+$")]
    #: Each header sent to the server, by name.
    headers: dict[str, str] = Field(default_factory=dict)
    #: Left out of the entry when it has none, as other clients write one.
    oauth: McpOAuth | None = Field(default=None, exclude_if=lambda oauth: oauth is None)


class McpOAuth(ContractModel):
    """The OAuth client a remote server's sign-in uses, under the names Claude Code gives it."""

    model_config = ConfigDict(
        alias_generator=to_camel, validate_by_name=True, serialize_by_alias=True
    )

    #: The client the server knows kinby as. With it, the hub registers none.
    client_id: Annotated[str, Field(min_length=1)] | None = None
    client_secret: str | None = None
    #: What the sign-in asks for, in place of what the server names.
    scopes: list[str] = Field(default_factory=list)


class McpStdioEntry(ContractModel):
    """A local server, which a launcher the image ships runs in the instance's container."""

    type: Literal["stdio"] = "stdio"
    command: Annotated[str, AfterValidator(_launcher)]
    args: Annotated[list[str], AfterValidator(_package_first)] = Field(
        default_factory=list, validate_default=True
    )
    #: The variables the server gets, and the only ones.
    env: dict[EnvVariable, str] = Field(default_factory=dict)


def _typed(entry: object) -> object:
    """The entry with the type its fields name when it names none, as Cursor writes one."""
    if not isinstance(entry, dict):
        return entry
    if entry.get("type") == "sse":
        raise ValueError(
            "The sse transport is deprecated, so kinby does not take it. "
            "Give the server's HTTP address as an http entry."
        )
    if "type" in entry:
        return entry
    if "url" in entry:
        return {"type": "http", **entry}
    if "command" in entry:
        return {"type": "stdio", **entry}
    return entry


#: The ``mcpServers`` entry other MCP clients use (ADR 0127). A value may hold ``${VAR}`` or
#: ``${VAR:-default}``, which a turn fills from the instance's secrets.
type McpServerEntry = Annotated[
    McpHttpEntry | McpStdioEntry, Field(discriminator="type"), BeforeValidator(_typed)
]


class ToolState(StrEnum):
    """How one tool reaches an instance's turns (ADR 0129)."""

    #: The model is sent its definition on every call.
    LOADED = "loaded"
    #: The model finds it through tool search.
    SEARCHABLE = "searchable"
    OFF = "off"


class BuiltInToolGroup(StrEnum):
    """A tool group kinby ships, whose states the manifest holds (ADR 0129). Each MCP server an
    instance picks is a tool group too."""

    DEFAULTS = "defaults"
    MEMORY = "memory"
    BROWSER = "browser"
    AUTHORED = "authored"
    REMINDERS = "reminders"


class ToolGroupStates(ContractModel):
    """What an instance set for one tool group (ADR 0129). What it leaves unset takes the
    group's own: the library MCP server's, or kinby's for a built-in group."""

    #: The group's switch. Off, every tool of the group is off.
    on: bool = True
    #: The state of each tool with none of its own, or null for the group's own.
    default_state: ToolState | None = None
    #: The tools the instance gave a state of their own, by name.
    tool_states: dict[str, ToolState] = Field(default_factory=dict)


class McpServer(ContractModel):
    """An MCP server's definition, as the library keeps it: its entry, and kinby's own fields
    beside it."""

    entry: McpServerEntry
    #: The state of each of the server's tools that has none of its own. A definition stored
    #: before tool states holds an include list, which reads as off.
    default_state: ToolState = ToolState.SEARCHABLE
    #: The tools with a state of their own, by the name the server gives them.
    tool_states: dict[str, ToolState] = Field(default_factory=dict)


class LibraryMcpServerReadCommand(ContractModel):
    name: McpServerName


class McpServerResult(ContractModel):
    name: McpServerName
    server: McpServer
    #: The hash of the definition's file.
    hash: FileHash


class LibraryMcpServerWriteCommand(ContractModel):
    """Write an MCP server's definition, adding the server when ``hash`` is null."""

    name: McpServerName
    server: McpServer
    hash: FileHash | None


class LibraryMcpServerDeleteCommand(ContractModel):
    name: McpServerName
    hash: FileHash


class McpRegistrySearchCommand(ContractModel):
    """Search the MCP Registry, the public catalogue of MCP servers. Only the words reach it, and
    nothing joins the library."""

    words: Annotated[str, Field(min_length=1)]


class McpRegistryVariable(ContractModel):
    """A variable a record marks required or secret, which the instance's secrets fill."""

    name: str
    secret: bool
    description: str | None


class McpRegistryServer(ContractModel):
    """One latest record of the MCP Registry, as kinby would add it to the library."""

    #: The record's name, such as ``app.linear/linear``.
    name: str
    description: str
    version: str
    #: The entry kinby would write: a remote over Streamable HTTP when the record has one, else
    #: an npm package through npx or a pypi package through uvx. None when kinby can't run it.
    entry: McpServerEntry | None
    #: Why kinby can't run the record, when ``entry`` is None.
    reason: str | None
    variables: list[McpRegistryVariable]


class McpRegistrySearchResult(ContractModel):
    servers: list[McpRegistryServer]


class InstancePicksGetCommand(ContractModel):
    instance_id: UUID


class McpServerChoice(ContractModel):
    """An MCP server an instance should hold, whether the user trusts its read-only hints, and
    the tool states the instance set for it."""

    name: McpServerName
    trust_hints: bool = False
    states: ToolGroupStates = Field(default_factory=ToolGroupStates)


class InstancePicksSetCommand(ContractModel):
    instance_id: UUID
    #: Every library skill the instance should hold. A pick left out is dropped.
    skills: list[SkillName]
    #: Every library MCP server the instance should hold. A pick left out is dropped.
    mcp_servers: list[McpServerChoice]
    #: The lock's hash the client read. The set is refused as STALE when the picks changed since.
    hash: FileHash | None


class PickState(StrEnum):
    """How a pick stands against its lock entry and the library."""

    UP_TO_DATE = "up-to-date"
    #: The library's entry changed since the instance's copy was taken from it.
    BEHIND = "behind"
    #: The instance's copy no longer matches its lock entry, so an update keeps it.
    EDITED = "edited"


class SkillPick(ContractModel):
    name: SkillName
    #: Where the library entry it was copied from came from.
    source: LibrarySource
    state: PickState


class McpServerPick(ContractModel):
    name: McpServerName
    #: Whether a tool the server declares read-only runs as a read. Until then every call is a
    #: write.
    trust_hints: bool
    #: Up to date or behind. The instance holds no copy of its own to edit.
    state: PickState
    #: How its MCP sign-in stands, or null when the server asks for none.
    sign_in: LoginState | None = None
    #: The tool states the instance set for it, which a picks set sends back.
    states: ToolGroupStates = Field(default_factory=ToolGroupStates)


class InstancePicksResult(ContractModel):
    #: By name. A pick whose folder the instance deleted is no pick.
    picks: list[SkillPick]
    #: By name.
    mcp_servers: list[McpServerPick]
    #: The hash of the instance's ``skills-lock.json``. Null when it has none.
    hash: FileHash | None


class WorkbenchPicksGetCommand(ContractModel):
    workbench_id: UUID


class WorkbenchPicksSetCommand(ContractModel):
    workbench_id: UUID
    #: Every library skill the workbench should hold. A pick left out is dropped.
    skills: list[SkillName]
    #: The lock's hash the client read. The set is refused as STALE when the picks changed since.
    hash: FileHash | None


class WorkbenchPicksResult(ContractModel):
    #: By name.
    picks: list[SkillPick]
    #: The hash of the workbench's ``skills-lock.json``. Null when it has none.
    hash: FileHash | None


class InstanceToolsetGetCommand(ContractModel):
    instance_id: UUID


class ToolStateSource(StrEnum):
    """Where a tool's state came from."""

    #: Its tool group's default state, or the group's switch when it is off.
    GROUP = "group"
    #: Its own state in the library's MCP server.
    LIBRARY = "library"
    #: Its own state, as the instance changed it.
    INSTANCE = "instance"
    #: Off whatever its state, as the instance lacks what it needs: web_search its search
    #: backend's key.
    UNAVAILABLE = "unavailable"


class GroupTool(ContractModel):
    #: For an MCP server's tool, the name the server gives it.
    name: str
    description: str
    state: ToolState
    source: ToolStateSource
    #: About how many tokens its definition adds to a model call that is sent it.
    tokens: int


class ToolGroup(ContractModel):
    """A tool group, with each tool in the state the instance's next turn gives it (ADR 0129)."""

    on: bool
    #: The state of each tool with none of its own, while the group is on.
    default_state: ToolState
    #: By name. Null until a turn lists them: an MCP server's until the first turn connected to
    #: it, and the authored tools until the instance's first turn.
    tools: list[GroupTool] | None
    #: What the definitions of its loaded tools add to every model call, in tokens.
    loaded_tokens: int
    #: What the instance set for it, which a tool states set sends back changed.
    instance_states: ToolGroupStates


class BuiltInGroup(ToolGroup):
    group: BuiltInToolGroup


class McpServerGroup(ToolGroup):
    server: McpServerName


class SearchSetup(ContractModel):
    backend: SearchBackend
    #: Where the instance holds the backend's key, or the URL of the user's SearXNG server.
    variable: str
    is_set: bool


class AuthoredTool(ContractModel):
    name: ToolName
    #: Whether the user marked it read-only, so the gate lets it run as a read.
    read_only: bool


class InstanceToolsetResult(ContractModel):
    """What an instance can do outside its workspace, as its files have it."""

    #: In the order of BuiltInToolGroup.
    built_in_groups: list[BuiltInGroup]
    #: Each picked MCP server's, by name.
    mcp_server_groups: list[McpServerGroup]
    search: SearchSetup
    #: By name.
    mcp_servers: list[McpServerPick]
    #: The instance code's dependencies, as its pyproject.toml lists them.
    packages: list[str]
    #: As the instance code lists them.
    authored_tools: list[AuthoredTool]
    #: Whether the hub opens browsers for the instance.
    browser: bool
    #: The hash of the instance's kinby.toml and skills-lock.json, which hold its tool states.
    hash: FileHash


class InstanceToolStatesSetCommand(ContractModel):
    """Set the tool states of some of an instance's tool groups. Its next turn takes them."""

    instance_id: UUID
    #: The built-in groups to set, by group. A group left out keeps what it holds.
    built_in_groups: dict[BuiltInToolGroup, ToolGroupStates] = Field(default_factory=dict)
    #: The picked MCP servers to set, by name. A server left out keeps what it holds.
    mcp_servers: dict[McpServerName, ToolGroupStates] = Field(default_factory=dict)
    #: The toolset's hash the client read. The set is refused as STALE when it changed since.
    hash: FileHash


class HubSecretListCommand(ContractModel):
    pass


class HubSecretLink(ContractModel):
    """An instance's secret field that takes a hub secret."""

    instance_id: UUID
    manifest_id: str
    #: The secret setup field, by name.
    field: str


class HubSecret(ContractModel):
    """A hub secret as the hub shows it: by name, never its value."""

    name: HubSecretName
    #: In instance creation order.
    links: list[HubSecretLink] = Field(default_factory=list)


class HubSecretListResult(ContractModel):
    #: By name.
    secrets: list[HubSecret]


class HubSecretSetCommand(ContractModel):
    """Create or replace one hub secret. The result carries no value back."""

    model_config = ConfigDict(hide_input_in_errors=True)

    name: HubSecretName
    value: Annotated[SecretStr, Field(min_length=1)]
    #: The linked running instances to recreate once their secrets hold the new value.
    recreate: list[UUID] = Field(default_factory=list)

    @field_serializer("value", when_used="json")
    def serialize_value(self, value: SecretStr) -> str:
        return value.get_secret_value()


class HubSecretSetResult(ContractModel):
    operation_id: UUID


class HubSecretDeleteCommand(ContractModel):
    name: HubSecretName


class HubSecretDeleteResult(ContractModel):
    #: Each instance's field keeps the value it held.
    unlinked: list[HubSecretLink]


#: A channel kind, by its entry point's name in the ``kinby.channels`` group.
type ChannelKindName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ChannelKindsCommand(ContractModel):
    pass


class ChannelKindDescription(ContractModel):
    """A channel kind the hub found, and what a channel of it asks for."""

    kind: ChannelKindName
    #: The value of a secret field is kept as a hub secret.
    settings: list[SetupField]
    #: A channel of it sends nothing until the user sends it the pairing code.
    pairs: bool


class ChannelKindsResult(ContractModel):
    #: By name.
    kinds: list[ChannelKindDescription]


class ChannelFailure(ContractModel):
    """The last send through a channel that failed."""

    at: datetime
    error: str


class Channel(ContractModel):
    """A channel as the hub shows it: never the value of a secret setting."""

    channel_id: UUID
    name: str
    kind: ChannelKindName
    #: Each setting, by field name. A secret field holds the name of the hub secret with its value.
    settings: dict[str, SetupValue]
    enabled: bool
    paired: bool
    #: What the user sends through the channel to pair it, until it is paired.
    pairing_code: str | None = None
    pairing_expires_at: datetime | None = None
    #: The instances whose notifications it does not send.
    muted: list[UUID] = Field(default_factory=list)
    last_sent_at: datetime | None = None
    last_failure: ChannelFailure | None = None


class ChannelListCommand(ContractModel):
    pass


class ChannelListResult(ContractModel):
    #: In creation order.
    channels: list[Channel]


class ChannelCreateCommand(ContractModel):
    """Set up a channel of one kind. The hub keeps its secret settings as hub secrets."""

    model_config = ConfigDict(hide_input_in_errors=True)

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    kind: ChannelKindName
    #: The kind's configuration settings, by field name.
    settings: dict[str, SetupValue] = Field(default_factory=dict)
    #: The kind's secret settings, by field name.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class ChannelUpdateCommand(ContractModel):
    """Change what the command sends of one channel, and keep the rest."""

    model_config = ConfigDict(hide_input_in_errors=True)

    channel_id: UUID
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    enabled: bool | None = None
    settings: dict[str, SetupValue] = Field(default_factory=dict)
    #: Each one replaces the value of the hub secret that holds it.
    secrets: dict[str, SecretStr] = Field(default_factory=dict)

    @field_serializer("secrets", when_used="json")
    def serialize_secrets(self, secrets: dict[str, SecretStr]) -> dict[str, str]:
        return {name: value.get_secret_value() for name, value in secrets.items()}


class ChannelDeleteCommand(ContractModel):
    """Delete a channel, with its hub secrets and the notifications it has still to send."""

    channel_id: UUID


class ChannelTestCommand(ContractModel):
    """Send a test notification through a paired channel now."""

    channel_id: UUID


class ChannelMuteCommand(ContractModel):
    channel_id: UUID
    instance_id: UUID


class NotificationRaiseCommand(NotificationContent):
    """A notification an instance raises on its hub route. The hub adds its header and link."""

    #: Unique among the instance's notifications. Raising a key again returns its notification.
    key: Annotated[str, Field(min_length=1)]
    #: The thread it came from, which its link opens.
    thread_id: UUID


class NotificationRaiseResult(ContractModel):
    notification_id: UUID


class BrowserOpenCommand(ContractModel):
    """Open the hub's browser for one turn of the instance that calls, unless it is open. A
    browser opened without the profile refuses it."""

    #: The turn, or the takeover the user started with no turn.
    turn_id: UUID
    #: The instance's profile the browser opens with, signed in.
    profile: BrowserProfileName | None = None


class BrowserOpenResult(ContractModel):
    pass


#: The most a turn uploads to a page in one call, or a page downloads in one action, in bytes.
BROWSER_FILE_BYTES = 10 * 1024 * 1024
#: The largest frame on an instance's hub route: a browser file, base64-encoded, and its call.
HUB_ROUTE_FRAME_BYTES = BROWSER_FILE_BYTES * 4 // 3 + 1024 * 1024


class BrowserFile(ContractModel):
    """A file on its way to a page, or from one."""

    name: str
    #: base64-encoded.
    content: Annotated[str, Field(max_length=BROWSER_FILE_BYTES * 4 // 3 + 4)]


class BrowserNavigate(ContractModel):
    type: Literal["navigate"] = "navigate"
    url: str


class BrowserScroll(ContractModel):
    type: Literal["scroll"] = "scroll"
    direction: Literal["up", "down"]
    #: The element to scroll into view instead, by its ref in a snapshot.
    ref: str | None = None


class BrowserWait(ContractModel):
    type: Literal["wait"] = "wait"
    #: The text to wait for. Without it, wait for the page to finish loading.
    text: str | None = None
    seconds: Annotated[float, Field(gt=0, le=60)]


class BrowserClick(ContractModel):
    type: Literal["click"] = "click"
    ref: str


class BrowserType(ContractModel):
    """Type *text* into a field, in place of what it holds."""

    type: Literal["type"] = "type"
    ref: str
    text: str


class BrowserSelect(ContractModel):
    """Select an option of a list, by its value or its label."""

    type: Literal["select"] = "select"
    ref: str
    value: str


class BrowserPress(ContractModel):
    """Press a key on the element that has the focus."""

    type: Literal["press"] = "press"
    key: str


class BrowserUpload(ContractModel):
    """Attach *file* to a file field."""

    type: Literal["upload"] = "upload"
    ref: str
    file: BrowserFile


type VaultEntryName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


class VaultField(StrEnum):
    """What of a vault entry the hub fills into a page."""

    USERNAME = "username"
    PASSWORD = "password"
    #: The current code of the entry's TOTP seed.
    TOTP = "totp"


class BrowserFillCredential(ContractModel):
    """Fill a field with the *field* of the vault entry *name*. The hub fills it on the entry's
    site only, a password into a password field only, and the turn never reads the value."""

    type: Literal["fill_credential"] = "fill_credential"
    ref: str
    name: VaultEntryName
    field: VaultField


BrowserPageAction = Annotated[
    BrowserNavigate
    | BrowserScroll
    | BrowserWait
    | BrowserClick
    | BrowserType
    | BrowserSelect
    | BrowserPress
    | BrowserUpload
    | BrowserFillCredential,
    Field(discriminator="type"),
]


class BrowserRunCommand(ContractModel):
    """Run one action on the page of a turn of the instance that calls."""

    turn_id: UUID
    action: BrowserPageAction


class BrowserPage(ContractModel):
    """Where the turn's page is after an action, and the files it downloaded since the last."""

    url: str
    title: str
    downloads: tuple[BrowserFile, ...] = ()


class BrowserSnapshotCommand(ContractModel):
    """The page's accessibility tree with a ref on each element, cut at *max_chars*.
    *interactive* keeps only the elements the page lets you act on."""

    turn_id: UUID
    interactive: bool
    max_chars: Annotated[int, Field(ge=1)]


class BrowserTextCommand(ContractModel):
    """The text of the element with *ref*, or of the whole page."""

    turn_id: UUID
    ref: str | None = None


class BrowserPageRead(ContractModel):
    """What the browser read from the page at *url*."""

    url: str
    text: str


class BrowserScreenshotCommand(ContractModel):
    turn_id: UUID


class BrowserScreenshot(ContractModel):
    #: The page's viewport as a PNG, base64-encoded.
    image: str


class BrowserCloseCommand(ContractModel):
    """Close the turn's browser, if it is open, saving its state back to its profile."""

    turn_id: UUID


class BrowserCloseResult(ContractModel):
    pass


type BrowserProfileName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)
]


class BrowserProfile(ContractModel):
    """A named signed-in state of one instance's browser. Its cookies never leave the hub."""

    name: BrowserProfileName
    #: The host of the page it was saved on, such as www.linkedin.com.
    site: str


class BrowserProfileListResult(ContractModel):
    #: By name.
    profiles: tuple[BrowserProfile, ...]


class BrowserProfilesCommand(ContractModel):
    """List the profiles of the instance that calls."""


class BrowserProfileSaveCommand(ContractModel):
    """Save the state of a turn's browser as a profile of the instance that calls, replacing one
    by that name, for the site of its page. The turn's state is saved back to it when the turn
    ends."""

    #: The turn, or the takeover the user started with no turn.
    turn_id: UUID
    name: BrowserProfileName


class BrowserProfileListCommand(ContractModel):
    instance_id: UUID


class BrowserProfileRenameCommand(ContractModel):
    instance_id: UUID
    name: BrowserProfileName
    new_name: BrowserProfileName


class BrowserProfileDeleteCommand(ContractModel):
    instance_id: UUID
    name: BrowserProfileName


class VaultEntry(ContractModel):
    """One sign-in in an instance's vault, as anyone but the hub sees it: its values never leave
    the hub."""

    name: VaultEntryName
    #: The origin of the pages it fills, such as https://www.linkedin.com.
    site: str


class VaultEntryListResult(ContractModel):
    #: By name.
    entries: tuple[VaultEntry, ...]


class BrowserVaultCommand(ContractModel):
    """List the vault entries of the instance that calls."""


class VaultEntryListCommand(ContractModel):
    instance_id: UUID


class VaultEntryAddCommand(ContractModel):
    """Add a sign-in to an instance's vault. The result carries no value back."""

    model_config = ConfigDict(hide_input_in_errors=True)

    instance_id: UUID
    name: VaultEntryName
    #: A URL of the site, whose origin the entry is bound to.
    site: str
    username: Annotated[SecretStr, Field(min_length=1)]
    password: Annotated[SecretStr, Field(min_length=1)]
    #: The base32 seed of the site's authenticator codes.
    totp_seed: Annotated[SecretStr, Field(min_length=1)] | None = None

    @field_serializer("username", "password", "totp_seed", when_used="json")
    def serialize_value(self, value: SecretStr | None) -> str | None:
        return None if value is None else value.get_secret_value()


class VaultEntryEditCommand(ContractModel):
    """Replace what an entry of an instance's vault holds. Each value left out keeps the one
    saved. The result carries no value back."""

    model_config = ConfigDict(hide_input_in_errors=True)

    instance_id: UUID
    name: VaultEntryName
    site: str | None = None
    username: Annotated[SecretStr, Field(min_length=1)] | None = None
    password: Annotated[SecretStr, Field(min_length=1)] | None = None
    totp_seed: Annotated[SecretStr, Field(min_length=1)] | None = None

    @field_serializer("username", "password", "totp_seed", when_used="json")
    def serialize_value(self, value: SecretStr | None) -> str | None:
        return None if value is None else value.get_secret_value()


class VaultEntryDeleteCommand(ContractModel):
    instance_id: UUID
    name: VaultEntryName


class DeliveryStatus(StrEnum):
    """Where one notification stands on one channel."""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    #: The channel mutes the notification's instance, so it is never sent.
    MUTED = "muted"


class NotificationDelivery(ContractModel):
    channel_id: UUID
    status: DeliveryStatus


class ReplyStatus(StrEnum):
    """What came of a reply."""

    #: Recorded, and not applied yet.
    RECEIVED = "received"
    APPLIED = "applied"
    #: It answered something already settled, so it changed nothing.
    STALE = "stale"
    FAILED = "failed"


class NotificationReply(ContractModel):
    #: One of the notification's options. None for "Mute this instance".
    option: str | None
    #: The channel it came through. None for a reply from the web app.
    channel_id: UUID | None
    received_at: datetime
    status: ReplyStatus
    #: What came of it, as the channel's message shows it once edited. None until applied.
    outcome: str | None = None


class Notification(ContractModel):
    """A notification an instance raised, where it was delivered, and how the user replied."""

    notification_id: UUID
    instance_id: UUID
    #: None for a notification kinby raised itself, such as an instance notice.
    thread_id: UUID | None
    #: The persona name and where the notification came from.
    header: str
    title: str
    text: str
    #: The page of the web app it came from. None while the hub has no public URL.
    link: str | None
    options: list[str]
    raised_at: datetime
    deliveries: list[NotificationDelivery]
    #: Oldest first.
    replies: list[NotificationReply]


class NotificationListCommand(ContractModel):
    """The notifications of one instance or one thread, or every one without either."""

    instance_id: UUID | None = None
    thread_id: UUID | None = None
    #: Where the previous page ended. The next page holds the notifications raised before it.
    cursor: UUID | None = None
    #: The most notifications on a page, the newest ones. Without one, a single page holds every
    #: notification.
    limit: int | None = Field(default=None, ge=1)


class NotificationListResult(ContractModel):
    #: Oldest first.
    notifications: list[Notification]
    #: What the next page holds the notifications raised before, or null on the last page.
    cursor: UUID | None


class NotificationReplyCommand(ContractModel):
    """Answer a notification with one of its options, as a reply through a channel would."""

    notification_id: UUID
    option: str


type StepId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
#: The name of a value a work item carries or a step result declares, such as ``branch``.
type ValueName = Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*$")]
#: One value of a work item or of a step result.
type StepValue = bool | int | str
#: An instance tool, by its function's name.
type ToolName = Annotated[str, Field(min_length=1)]
#: An instance hook, by its function's name.
type HookName = Annotated[str, Field(min_length=1)]


class CodingClient(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    #: The Antigravity CLI.
    AGY = "agy"


class Engine(StrEnum):
    """What runs an agent step: a kinby turn, or a coding client, which keeps a session."""

    KINBY = "kinby"
    CLAUDE = "claude"
    CODEX = "codex"
    #: The Antigravity CLI.
    AGY = "agy"


#: A model a coding client runs, by a name or alias the client accepts, such as
#: ``claude-opus-5-5``.
type CodingModel = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$")]


class ReasoningEffort(StrEnum):
    """How hard a coding client reasons."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class FactoryRunStatus(StrEnum):
    """Where a factory run stands."""

    #: Its current step runs on its line's workbench.
    RUNNING = "running"
    #: Its current step waits for its line's workbench, which runs one step at a time.
    QUEUED = "queued"
    #: It waits on a signal or on the user's approval, and holds no workbench.
    PARKED = "parked"
    #: It stopped for the user, keeping everything done so far.
    NEEDS_HUMAN = "needs-human"
    DONE = "done"
    CANCELLED = "cancelled"


class StepEnding(StrEnum):
    """How one attempt at a step ended."""

    #: The step did its work. The result's outcome says what the run does next.
    CLEAN = "clean"
    #: The step failed. The run tries it again under its ``retry``.
    FAILED = "failed"
    #: The step ran past its ``timeout``. The run never tries it again.
    TIMED_OUT = "timed-out"
    #: The hub stopped while the attempt ran, which only a hub before ADR 0102 recorded. It
    #: counts as failed.
    INTERRUPTED = "interrupted"
    #: The step cannot run until the user supplies what it lacks. The run stops for them, and
    #: never tries the step again or sends its work back.
    NEEDS_HUMAN = "needs-human"
    #: The subscription's limit stopped the step's coding client. The step runs again at once on
    #: its fallback, or the run parks until a plan window resets, spending no retry either way.
    LIMITED = "limited"
    #: The gate asked the user about a call of a kinby turn on a workbench, or the turn asked them
    #: to take over its browser. The run parks until they answer or finish the takeover, which
    #: resumes the turn as the step's next attempt, spending no retry.
    ASKED = "asked"


#: One of an instance's lists of repository commands, by name.
type CommandListName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]


class RepositoryCommands(ContractModel):
    """The workbench's list of repository commands named *commands*, in a command step's run.

    The hub reads the list when the step starts. Its commands run as written, with no run values.
    """

    commands: CommandListName


class CommandStepRun(ContractModel):
    """Run each command in the run's folder without a shell, in order.

    The step passes when every command exits with code zero, and stops at the first that does not.
    """

    kind: Literal["command"] = "command"
    #: Empty on a workbench whose lists of repository commands the step runs are all empty.
    run: list[Annotated[str, Field(min_length=1)] | RepositoryCommands]
    #: How long the commands may run in all before the step fails. None lets them run.
    timeout_seconds: int | None = Field(default=None, ge=1)


class CodeStepRun(ContractModel):
    """Call one of the factory's tools, with no model turn around it.

    The tool's parameters named like a value of the run receive that value, and its ``run_id``
    parameter the run's id. A mapping the tool returns is the step result's values.
    """

    kind: Literal["code"] = "code"
    call: ToolName
    #: Set when the hub calls the factory's needs_human tool: the summary of the last attempt of
    #: the step the run stopped at. The tool's ``summary`` parameter receives it, and its
    #: ``step`` parameter that step's id.
    summary: str | None = None


class StepAnswer(ContractModel):
    """The user's answer to the ask a kinby turn on a workbench parked on. A finished takeover
    answers approve."""

    decision: Literal[ApprovalDecision.APPROVE, ApprovalDecision.DENY]
    #: What the model should do instead. Only a denial carries one.
    reason: str | None = None

    @model_validator(mode="after")
    def _reason_only_on_deny(self) -> Self:
        if self.decision is not ApprovalDecision.DENY and self.reason is not None:
            raise ValueError("An approval takes no reason; only a denial does.")
        return self


class AnsweredAsk(ContractModel):
    """The ask an earlier attempt's turn parked on, and the user's answer to it."""

    ask: WaitingApproval | WaitingTakeover
    answer: StepAnswer


class AgentStepRun(ContractModel):
    """Run a kinby turn in the run's folder, in no thread, with the prompt and the run's
    values."""

    kind: Literal["agent"] = "agent"
    #: The text of the step's prompt file.
    prompt: str
    #: The model the turn runs with, as provider:model.
    model: CodingModel
    #: The answered ask whose turn this attempt resumes on a workbench. None starts a new turn.
    answered: AnsweredAsk | None = None


class ClientStepRun(ContractModel):
    """Run a coding client in the run's folder, with the prompt and the run's values.

    No kinby turn runs around it. The client is killed once its timeout passes.
    """

    kind: Literal["client"] = "client"
    client: CodingClient
    #: The text of the step's prompt file.
    prompt: str
    #: The session to continue, an earlier step's. None starts a new one.
    resume: CodingSessionId | None = None
    timeout_seconds: Annotated[int, Field(ge=1)]
    #: The model and reasoning effort the client runs with. None leaves the client's default.
    model: CodingModel | None = None
    effort: ReasoningEffort | None = None


class RunFolder(ContractModel):
    """The folder a run works in on its workbench. The workbench cuts it when it lacks it."""

    #: The branch of the run worktree, on a workbench whose workspace is a git clone. None is a
    #: directory named for the run, unless ``named_by`` names the branch.
    branch: Annotated[str, Field(min_length=1)] | None
    #: The branch of origin a missing run worktree is cut from. None is origin's default branch.
    base: Annotated[str, Field(min_length=1)] | None = None
    #: The factory's tool that names the run worktree's branch and base, which the workbench calls
    #: in its workspace first. The step's result records them as ``branch`` and ``base``.
    named_by: ToolName | None = None


class RunFolderRemoveCommand(ContractModel):
    """Remove the folder of a run that ended done or cancelled, with a run worktree's branch."""

    run_id: UUID
    folder: RunFolder


class RunFolderRemoveResult(ContractModel):
    pass


class IntakeRunCommand(ContractModel):
    """Run a factory's intake tool on this workbench, in its workspace, and return the work items
    it finds."""

    factory: FactoryName
    call: ToolName
    #: What the tool's ``signal`` parameter receives: the delivery that fired the intake, or empty.
    signal: dict[str, JsonValue] = Field(default_factory=dict)


class IntakeRunResult(ContractModel):
    #: In the order the tool returned them.
    work_items: list[dict[ValueName, StepValue]]


class StepRunCommand(ContractModel):
    """Run one step of a factory run on this workbench, and return its result."""

    step: Annotated[
        AgentStepRun | ClientStepRun | CommandStepRun | CodeStepRun, Field(discriminator="kind")
    ]
    #: The run and step this is. A turn the step runs records it as its origin.
    origin: FactoryRunOrigin
    #: The attempt at the step this is. None for the factory's needs_human and ended calls,
    #: which are none.
    attempt: int | None = None
    #: The step's check, a hook of the factory's folder that records the step result once the
    #: step ends, however it ended.
    hook: HookName | None = None
    #: The factory version whose tools and checks the step runs, which the hub keeps in the
    #: workbench's factories mount. None runs the factory's latest.
    version: GitCommit | None = None
    work_item: dict[ValueName, StepValue]
    #: Every value the run's earlier steps recorded, and the named values its factory requires
    #: that the workbench holds, by name.
    results: dict[ValueName, StepValue] = Field(default_factory=dict)
    #: Where the step runs. A step that names none fails.
    folder: RunFolder | None = None
    #: Cut the folder again from the base before the step, dropping all it held: the run went
    #: back to its first step to start over.
    fresh_folder: bool = False


class StepUsage(ContractModel):
    """What one attempt at a step on a workbench spent: its model calls on the API, priced where
    the model is known, and its coding client's run on a subscription."""

    api: ApiUse | None = None
    delegated_run: DelegatedRun | None = None


class StepResult(ContractModel):
    """What one attempt at a step hands back to the hub."""

    ending: StepEnding
    #: The declared outcome the result names. None takes the next step.
    outcome: str | None = None
    values: dict[ValueName, StepValue] = Field(default_factory=dict)
    #: What happened, for the user to read.
    summary: str = ""
    #: The coding client session a client step ran in, for a later step to resume.
    session: CodingSessionId | None = None
    #: When the plan window of a limited step resets. Only a limited step has one.
    resets_at: AwareDatetime | None = None
    #: What a step on a workbench spent. None for a step that ran no model.
    usage: StepUsage | None = None
    #: The approval or the takeover an asked step's turn parked on. Only an asked step has one.
    ask: WaitingApproval | WaitingTakeover | None = None
    #: The views a kinby turn wrote, which the hub reads from the workbench one at a time and
    #: writes to the run's owner.
    views: list[ViewId] = Field(default_factory=list)

    @model_validator(mode="after")
    def _resets_at_only_when_limited(self) -> Self:
        limited = self.ending is StepEnding.LIMITED
        if limited and self.resets_at is None:
            raise ValueError("A limited step needs resets_at, the time its plan window resets.")
        if not limited and self.resets_at is not None:
            raise ValueError(f"A {self.ending} step has no resets_at; only a limited step has one.")
        return self

    @model_validator(mode="after")
    def _ask_only_when_asked(self) -> Self:
        asked = self.ending is StepEnding.ASKED
        if asked and self.ask is None:
            raise ValueError("An asked step needs ask, the approval its turn parked on.")
        if not asked and self.ask is not None:
            raise ValueError(f"A {self.ending} step has no ask; only an asked step has one.")
        return self


class FactoryRun(ContractModel):
    """One work item's trip through a factory's steps."""

    run_id: UUID
    factory: FactoryName
    #: The owner of its line, or for a run made before lines, the instance that handed it in.
    instance_id: UUID
    #: The line it runs on. None for a run made before lines, whose steps ran in instances.
    line_id: UUID | None = None
    work_item: dict[ValueName, StepValue]
    status: FactoryRunStatus
    #: The step the run is at. None once it is done.
    step: StepId | None
    #: When a run parked until its plan window resets tries its step again. None for any other.
    wakes_at: AwareDatetime | None = None
    #: The factory version the run started on, whose files its steps read. None for a run
    #: started before runs kept one, or of a factory kinby ships that the hub holds no version
    #: of, which reads the latest.
    version: GitCommit | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class StepAttempt(ContractModel):
    """One attempt at one step of a factory run."""

    step: StepId
    #: Counted from 1 for each step of the run.
    attempt: int
    #: None while the attempt runs.
    ending: StepEnding | None
    outcome: str | None
    values: dict[ValueName, StepValue]
    summary: str
    #: The coding client session a client step ran in.
    session: CodingSessionId | None = None
    #: What a step on a workbench spent, a coding client counting only its own tokens.
    usage: StepUsage | None = None
    #: The approval or the takeover an asked attempt's turn parked on.
    ask: WaitingApproval | WaitingTakeover | None = None
    #: The user's answer to that ask, once they gave it.
    answer: StepAnswer | None = None
    #: The views the attempt wrote among the views of the run's instance.
    views: list[ViewId] = Field(default_factory=list)
    #: The factory version the attempt ran. None when its run kept none.
    version: GitCommit | None = None
    #: The engine and model an agent step's attempt ran on, its own or its fallback's. The model
    #: is None where the engine ran its default.
    engine: Engine | None = None
    model: CodingModel | None = None
    #: When the plan window of a limited attempt resets. Only a limited attempt has one.
    resets_at: AwareDatetime | None = None
    started_at: AwareDatetime
    ended_at: AwareDatetime | None


class RunStop(ContractModel):
    """A factory run that moved to done, cancelled or needs human, with what it did since its
    previous stop."""

    run_id: UUID
    factory: FactoryName
    work_item: dict[ValueName, StepValue]
    status: FactoryRunStatus
    #: Grows with each stop of the run, so the instance records each stop once.
    generation: int
    #: The attempts since the run's previous stop, in the order they started.
    attempts: list[StepAttempt]
    #: The name of the workbench a line's run works on, which marks what the owner remembers
    #: of it. None for a run made before lines.
    workbench: str | None = None


class FactoryRunListCommand(ContractModel):
    #: Only the runs of this factory. None lists every factory's, as a line's runs need.
    factory: FactoryName | None = None
    #: Only the runs in this status. None lists the runs in every status.
    status: FactoryRunStatus | None = None
    #: Only the runs this instance handed in, or whose lines it owns. None lists every
    #: instance's.
    instance_id: UUID | None = None
    #: Only the runs of this line. None lists every line's.
    line_id: UUID | None = None
    #: The last run of the previous page. The next page holds the runs handed in after it.
    cursor: UUID | None = None
    #: The most runs on a page. Null puts every run on one page.
    limit: int | None = Field(default=50, ge=1)


class FactoryRunListResult(ContractModel):
    #: Oldest first.
    runs: list[FactoryRun]
    #: What the next page starts after, or null on the last page.
    cursor: UUID | None


class FactoryRunGetCommand(ContractModel):
    run_id: UUID


class FactoryRunRetryCommand(ContractModel):
    """Try the step of a run that needs a human again, with the step's retries reset."""

    run_id: UUID
    #: Move the run to its factory's latest version first, which it keeps from then on. A step
    #: that's off there passes to the next step that's on.
    latest: bool = False


class FactoryRunSendBackCommand(ContractModel):
    """Send a run that needs a human or awaits approval back to an earlier step.

    Its retries and send-backs count afresh.
    """

    run_id: UUID
    step: StepId
    #: What the user tells the steps from there on, which they read as the run value ``notes``.
    notes: Annotated[str, Field(min_length=1)] | None = None
    #: Move the run to its factory's latest version first, which it keeps from then on. The step
    #: must be on, and before the run's step, there.
    latest: bool = False


class FactoryRunApproveCommand(ContractModel):
    """Approve a run parked at an approve step, which moves it on as the step's next outcome."""

    run_id: UUID


class FactoryRunAnswerCommand(ContractModel):
    """Answer the ask a run's kinby turn parked on, which resumes the turn as the step's next
    attempt."""

    run_id: UUID
    approval_id: UUID
    answer: StepAnswer


class FactoryRunTakeoverFinishCommand(ContractModel):
    """Resume the turn a run's kinby step parked on its takeover, with its page as the user left
    it, as the step's next attempt. The user drives the page with thread.takeover.start and
    thread.takeover.input, naming the line's workbench and the turn."""

    run_id: UUID
    takeover_id: UUID


class FactoryRunCancelCommand(ContractModel):
    """End a run that needs a human or is parked, where it is, keeping everything it did."""

    run_id: UUID


class FactoryRunDetail(ContractModel):
    run: FactoryRun
    #: Every attempt at every step, in the order they started.
    attempts: list[StepAttempt]
    #: The steps before the run's step in its factory, which a send back can go to.
    earlier_steps: list[StepId]
    #: The steps before the run's step in its factory's latest version, which a send back that
    #: moves the run there can go to.
    latest_earlier_steps: list[StepId]


class FactoryRunTranscriptCommand(ContractModel):
    """Read one page of the transcript of an attempt at an agent step of a line's run, from the
    run's workbench."""

    run_id: UUID
    step: StepId
    attempt: Annotated[int, Field(ge=1)]
    #: The line of the transcript the page starts at, counted from 0.
    cursor: Annotated[int, Field(ge=0)] = 0


class FactoryRunTranscript(ContractModel):
    """The events a coding client streamed in one attempt, in order. An attempt that streamed
    none, or that ran no engine, has none. An event too large for a page reads as
    ``{"type": "cut", "bytes": <its size>}``."""

    events: list[dict[str, JsonValue]]
    #: Where the next page starts. None once the transcript ends.
    cursor: int | None


class FactoryRunSubscribeCommand(ContractModel):
    """Follow every factory run of the hub as its state changes. Nothing is replayed."""


class ViewSummary(ContractModel):
    id: ViewId
    title: Annotated[str, Field(min_length=1)]
    updated_at: AwareDatetime


class View(ViewSummary):
    """A piece of UI an instance keeps: the page the agent wrote, as HTML, and the data the page
    reads as ``kinby.data``."""

    #: None for a view written for the view catalogue an older kinby drew, until it is written
    #: again.
    page: str | None
    data: dict[str, JsonValue]
    #: What the page last raised as the web app drew it, such as an uncaught script error. The next
    #: write of the view clears them.
    errors: list[str] = Field(default_factory=list)


class ViewListCommand(ContractModel):
    pass


class ViewListResult(ContractModel):
    #: By id.
    views: list[ViewSummary]


class ViewGetCommand(ContractModel):
    id: ViewId


class ViewSubscribeCommand(ContractModel):
    """Follow one view: the view as it is, then the whole view again after each write, until it
    is deleted."""

    id: ViewId


class ViewWriteCommand(ContractModel):
    """Create or replace a view, whole, as a step of a run the instance owns wrote it."""

    id: ViewId
    title: Annotated[str, Field(min_length=1)]
    page: str
    data: dict[str, JsonValue]


class ViewErrorsSetCommand(ContractModel):
    """Keep the errors a view's page raised as the web app drew it, in place of those it kept, so
    the agent reads them. The view does not change otherwise, and no thread records it."""

    id: ViewId
    #: The first ones are kept, each cut to length.
    errors: list[str]


class ViewDeleteCommand(ContractModel):
    id: ViewId
