"""Tie each wire method name to the command it takes and the result it returns."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from kinby.contracts.models import (
    AcceptedResult,
    BrowserCloseCommand,
    BrowserCloseResult,
    BrowserOpenCommand,
    BrowserOpenResult,
    BrowserPage,
    BrowserPageRead,
    BrowserProfile,
    BrowserProfileDeleteCommand,
    BrowserProfileListCommand,
    BrowserProfileListResult,
    BrowserProfileRenameCommand,
    BrowserProfileSaveCommand,
    BrowserProfilesCommand,
    BrowserRunCommand,
    BrowserScreenshot,
    BrowserScreenshotCommand,
    BrowserSnapshotCommand,
    BrowserTakeoverFinishCommand,
    BrowserTakeoverInputCommand,
    BrowserTakeoverStartCommand,
    BrowserTextCommand,
    BrowserVaultCommand,
    Channel,
    ChannelCreateCommand,
    ChannelDeleteCommand,
    ChannelKindsCommand,
    ChannelKindsResult,
    ChannelListCommand,
    ChannelListResult,
    ChannelMuteCommand,
    ChannelTestCommand,
    ChannelUpdateCommand,
    ConfigHistoryCommand,
    ConfigHistoryResult,
    ContractModel,
    DeclaredSetup,
    Event,
    FactoryChangeCommand,
    FactoryChangePreview,
    FactoryChangePreviewCommand,
    FactoryCheckCommand,
    FactoryCheckResult,
    FactoryEditCommand,
    FactoryGetCommand,
    FactoryListCommand,
    FactoryListResult,
    FactoryRemoveCommand,
    FactoryResetCommand,
    FactoryResult,
    FactoryRevertCommand,
    FactoryRun,
    FactoryRunAnswerCommand,
    FactoryRunApproveCommand,
    FactoryRunCancelCommand,
    FactoryRunDetail,
    FactoryRunGetCommand,
    FactoryRunListCommand,
    FactoryRunListResult,
    FactoryRunRetryCommand,
    FactoryRunSendBackCommand,
    FactoryRunSubscribeCommand,
    FactoryRunTakeoverFinishCommand,
    FactoryRunTranscript,
    FactoryRunTranscriptCommand,
    FactoryStepAddCommand,
    FactoryStepDeleteCommand,
    FactoryStepOffSetCommand,
    FactoryStepResetCommand,
    FactoryStepSaveCommand,
    FactoryVersionDiff,
    FactoryVersionDiffCommand,
    FactoryVersionListCommand,
    FactoryVersionListResult,
    HubSecretDeleteCommand,
    HubSecretDeleteResult,
    HubSecretListCommand,
    HubSecretListResult,
    HubSecretSetCommand,
    HubSecretSetResult,
    HubWriteCommand,
    HubWriteResult,
    ImageDescribeCommand,
    ImagePrepareCommand,
    ImagePrepareResult,
    InstanceAdoptCommand,
    InstanceAdoptPreviewCommand,
    InstanceAdoptPreviewResult,
    InstanceCreateCommand,
    InstanceDeleteCommand,
    InstanceDeletePreviewCommand,
    InstanceDeletePreviewResult,
    InstanceDrainCommand,
    InstanceDrainResult,
    InstanceListCommand,
    InstanceListResult,
    InstanceLoginStartCommand,
    InstanceLogsCommand,
    InstanceLogsResult,
    InstanceMcpSignInStartCommand,
    InstanceMcpSignOutCommand,
    InstancePicksGetCommand,
    InstancePicksResult,
    InstancePicksSetCommand,
    InstanceProbeCommand,
    InstanceProbeResult,
    InstanceRecreateCommand,
    InstanceRelayReadCommand,
    InstanceRelayReadResult,
    InstanceRemoveCommand,
    InstanceRestoreCommand,
    InstanceSecretsSetCommand,
    InstanceStartCommand,
    InstanceStatusCommand,
    InstanceStatusResult,
    InstanceStopCommand,
    InstanceToolsetGetCommand,
    InstanceToolsetResult,
    InstanceToolStatesSetCommand,
    InstanceUpdateCommand,
    IntakeRunCommand,
    IntakeRunResult,
    LibraryGitAddCommand,
    LibraryGitAddResult,
    LibraryGitPreviewCommand,
    LibraryGitPreviewResult,
    LibraryListCommand,
    LibraryListResult,
    LibraryMcpServerDeleteCommand,
    LibraryMcpServerReadCommand,
    LibraryMcpServerWriteCommand,
    LibrarySkillCheckCommand,
    LibrarySkillCheckResult,
    LibrarySkillDeleteCommand,
    LibrarySkillFileReadCommand,
    LibrarySkillMoveCommand,
    LibrarySkillReadCommand,
    LibrarySkillWriteCommand,
    LifecycleOperationResult,
    Line,
    LineGetCommand,
    LineHandInCommand,
    LineIntakeCommand,
    LineIntakeResult,
    LineListCommand,
    LineListResult,
    LineOwnedListCommand,
    LineOwnedListResult,
    LineOwnerSetCommand,
    LineRemoveCommand,
    LineSetupCommand,
    LineSetupDescribeCommand,
    LineSetupDescription,
    LineSetupResult,
    LineUpdateCommand,
    ManifestGetCommand,
    ManifestResult,
    ManifestSetCommand,
    McpRegistrySearchCommand,
    McpRegistrySearchResult,
    McpRouteCommand,
    McpRouteResult,
    McpServerResult,
    McpSignInSetup,
    McpSignInStartResult,
    MemoryAddCommand,
    MemoryCorrectCommand,
    MemoryForgetCommand,
    MemoryForgetResult,
    MemoryListCommand,
    MemoryListResult,
    MemoryOpenCommand,
    MemoryOpenResult,
    MemorySearchCommand,
    MemorySearchResult,
    MemoryStandingSetCommand,
    MemoryWriteResult,
    NotificationListCommand,
    NotificationListResult,
    NotificationRaiseCommand,
    NotificationRaiseResult,
    NotificationReply,
    NotificationReplyCommand,
    OperationGetCommand,
    OperationGetResult,
    PermissionsGetCommand,
    PermissionsResult,
    PermissionsSetCommand,
    ProfileGetCommand,
    ProfileResult,
    ProfileSetCommand,
    PromptGetCommand,
    PromptResult,
    PromptSetCommand,
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderListCommand,
    ReminderListResult,
    ReminderSummary,
    ReminderUpdateCommand,
    RoutineDeleteCommand,
    RoutineDeleteResult,
    RoutineFile,
    RoutineGrantAddCommand,
    RoutineGrantListCommand,
    RoutineGrantListResult,
    RoutineGrantRevokeCommand,
    RoutineListCommand,
    RoutineListResult,
    RoutineReadCommand,
    RoutineRenameCommand,
    RoutineRunCommand,
    RoutineSetEnabledCommand,
    RoutineWriteCommand,
    RunFolderRemoveCommand,
    RunFolderRemoveResult,
    RunStop,
    Scope,
    SkillCustomizeCommand,
    SkillDeleteCommand,
    SkillFileResult,
    SkillListCommand,
    SkillListResult,
    SkillReadCommand,
    SkillResult,
    SkillWriteCommand,
    StatsGetCommand,
    StatsGetResult,
    StatsRunsCommand,
    StatsRunsResult,
    StatsSummaryResult,
    StepResult,
    StepRunCommand,
    StreamUpdate,
    TakeoverFrame,
    ThreadApprovalRespondCommand,
    ThreadArchiveCommand,
    ThreadAskCommand,
    ThreadCompactCommand,
    ThreadContextGetCommand,
    ThreadContextResult,
    ThreadCreateCommand,
    ThreadCreateResult,
    ThreadListCommand,
    ThreadListResult,
    ThreadModeSetCommand,
    ThreadRenameCommand,
    ThreadSubscribeCommand,
    ThreadSummary,
    ThreadTakeoverFinishCommand,
    ThreadTakeoverInputCommand,
    ThreadTakeoverInputResult,
    ThreadTakeoverResumeCommand,
    ThreadTakeoverStartCommand,
    ThreadTurnDiffCommand,
    ThreadTurnDiffResult,
    ThreadTurnInterruptCommand,
    ThreadTurnListCommand,
    ThreadTurnListResult,
    ThreadTurnRateCommand,
    ThreadTurnRevertCommand,
    ThreadTurnRevertPreviewCommand,
    ThreadTurnRevertPreviewResult,
    ThreadTurnStartCommand,
    ThreadTurnTargetListCommand,
    ThreadTurnTargetListResult,
    ThreadUnarchiveCommand,
    ToolListCommand,
    ToolListResult,
    ToolReadOnlySetCommand,
    UploadGetCommand,
    UploadGetResult,
    UploadPutCommand,
    UploadPutResult,
    UsageGetCommand,
    UsageGetResult,
    VaultEntryAddCommand,
    VaultEntryDeleteCommand,
    VaultEntryEditCommand,
    VaultEntryListCommand,
    VaultEntryListResult,
    View,
    ViewDeleteCommand,
    ViewErrorsSetCommand,
    ViewGetCommand,
    ViewListCommand,
    ViewListResult,
    ViewSubscribeCommand,
    ViewWriteCommand,
    Workbench,
    WorkbenchCommandRunCommand,
    WorkbenchCommandRunResult,
    WorkbenchCommandsSetCommand,
    WorkbenchCreateCommand,
    WorkbenchCreateResult,
    WorkbenchDeleteCommand,
    WorkbenchDirectoryListCommand,
    WorkbenchDirectoryListResult,
    WorkbenchFileReadCommand,
    WorkbenchFileReadResult,
    WorkbenchGetCommand,
    WorkbenchListCommand,
    WorkbenchListResult,
    WorkbenchLoginAddCommand,
    WorkbenchLoginStartCommand,
    WorkbenchMemoryOpenCommand,
    WorkbenchMemorySearchCommand,
    WorkbenchOperationResult,
    WorkbenchPicksGetCommand,
    WorkbenchPicksResult,
    WorkbenchPicksSetCommand,
    WorkbenchRecreateCommand,
    WorkbenchRemoveCommand,
    WorkbenchRestoreCommand,
    WorkbenchSecretsSetCommand,
    WorkbenchStartCommand,
    WorkbenchStopCommand,
    WorkbenchUpdateCommand,
)


@dataclass(frozen=True)
class Method[Command: ContractModel, Result: ContractModel]:
    """A request/response method: one command in, one result out."""

    name: str
    scope: Scope
    command: type[Command]
    result: type[Result]
    #: A second scope that reaches this method, for a token that holds no other.
    alternative_scope: Scope | None = None


@dataclass(frozen=True)
class Subscription[Command: ContractModel, Item: ContractModel]:
    """A streaming method: one command in, a stream of items out."""

    name: str
    scope: Scope
    command: type[Command]
    item: type[Item]
    #: What it carries between its numbered items without moving the subscriber's cursor, such as
    #: a draft's stream updates (ADR 0141).
    update: type[Item] | None = None


THREAD_CREATE = Method(
    "thread.create", Scope.THREAD_OPERATE, ThreadCreateCommand, ThreadCreateResult
)
THREAD_LIST = Method("thread.list", Scope.THREAD_READ, ThreadListCommand, ThreadListResult)
THREAD_RENAME = Method("thread.rename", Scope.THREAD_OPERATE, ThreadRenameCommand, ThreadSummary)
THREAD_ARCHIVE = Method("thread.archive", Scope.THREAD_OPERATE, ThreadArchiveCommand, ThreadSummary)
THREAD_UNARCHIVE = Method(
    "thread.unarchive", Scope.THREAD_OPERATE, ThreadUnarchiveCommand, ThreadSummary
)
THREAD_MODE_SET = Method(
    "thread.mode.set", Scope.THREAD_ADMIN, ThreadModeSetCommand, AcceptedResult
)
THREAD_TURN_START = Method(
    "thread.turn.start", Scope.THREAD_OPERATE, ThreadTurnStartCommand, AcceptedResult
)
THREAD_TURN_DIFF = Method(
    "thread.turn.diff", Scope.THREAD_READ, ThreadTurnDiffCommand, ThreadTurnDiffResult
)
THREAD_TURN_REVERT = Method(
    "thread.turn.revert", Scope.THREAD_OPERATE, ThreadTurnRevertCommand, AcceptedResult
)
THREAD_TURN_REVERT_PREVIEW = Method(
    "thread.turn.revert.preview",
    Scope.THREAD_READ,
    ThreadTurnRevertPreviewCommand,
    ThreadTurnRevertPreviewResult,
)
THREAD_TURN_LIST = Method(
    "thread.turn.list", Scope.THREAD_READ, ThreadTurnListCommand, ThreadTurnListResult
)
THREAD_TURN_TARGET_LIST = Method(
    "thread.turn.target.list",
    Scope.THREAD_READ,
    ThreadTurnTargetListCommand,
    ThreadTurnTargetListResult,
)
THREAD_TURN_INTERRUPT = Method(
    "thread.turn.interrupt",
    Scope.THREAD_OPERATE,
    ThreadTurnInterruptCommand,
    AcceptedResult,
)
THREAD_TURN_RATE = Method(
    "thread.turn.rate", Scope.THREAD_RATE, ThreadTurnRateCommand, AcceptedResult
)
THREAD_APPROVAL_RESPOND = Method(
    "thread.approval.respond",
    Scope.THREAD_OPERATE,
    ThreadApprovalRespondCommand,
    AcceptedResult,
)
#: The user compacts the thread. The agent has no tool for it (ADR 0123).
THREAD_COMPACT = Method(
    "thread.compact", Scope.THREAD_OPERATE, ThreadCompactCommand, AcceptedResult
)
THREAD_CONTEXT_GET = Method(
    "thread.context.get", Scope.THREAD_READ, ThreadContextGetCommand, ThreadContextResult
)
THREAD_TAKEOVER_START = Subscription(
    "thread.takeover.start", Scope.THREAD_OPERATE, ThreadTakeoverStartCommand, TakeoverFrame
)
THREAD_TAKEOVER_INPUT = Method(
    "thread.takeover.input",
    Scope.THREAD_OPERATE,
    ThreadTakeoverInputCommand,
    ThreadTakeoverInputResult,
)
THREAD_TAKEOVER_FINISH = Method(
    "thread.takeover.finish", Scope.THREAD_OPERATE, ThreadTakeoverFinishCommand, AcceptedResult
)
THREAD_TAKEOVER_RESUME = Method(
    "thread.takeover.resume", Scope.THREAD_OPERATE, ThreadTakeoverResumeCommand, AcceptedResult
)
BROWSER_TAKEOVER_START = Subscription(
    "browser.takeover.start", Scope.INSTANCE_ADMIN, BrowserTakeoverStartCommand, TakeoverFrame
)
BROWSER_TAKEOVER_INPUT = Method(
    "browser.takeover.input",
    Scope.INSTANCE_ADMIN,
    BrowserTakeoverInputCommand,
    ThreadTakeoverInputResult,
)
BROWSER_TAKEOVER_FINISH = Method(
    "browser.takeover.finish", Scope.INSTANCE_ADMIN, BrowserTakeoverFinishCommand, BrowserProfile
)
UPLOAD_PUT = Method("upload.put", Scope.THREAD_OPERATE, UploadPutCommand, UploadPutResult)
UPLOAD_GET = Method("upload.get", Scope.THREAD_READ, UploadGetCommand, UploadGetResult)
USAGE_GET = Method("usage.get", Scope.INSTANCE_READ, UsageGetCommand, UsageGetResult)
STATS_GET = Method("stats.get", Scope.INSTANCE_READ, StatsGetCommand, StatsGetResult)
THREAD_SUBSCRIBE = Subscription(
    "thread.subscribe", Scope.THREAD_READ, ThreadSubscribeCommand, Event, StreamUpdate
)

INSTANCE_PROBE = Method(
    "instance.probe", Scope.INSTANCE_LIFECYCLE, InstanceProbeCommand, InstanceProbeResult
)
INSTANCE_DRAIN = Method(
    "instance.drain", Scope.INSTANCE_LIFECYCLE, InstanceDrainCommand, InstanceDrainResult
)
#: The hub runs one step of a factory run on the workbench of the run's line.
STEP_RUN = Method("step.run", Scope.INSTANCE_LIFECYCLE, StepRunCommand, StepResult)
#: The hub tells the owner of a factory run's line that the run stopped.
RUN_STOPPED = Method("run.stopped", Scope.INSTANCE_LIFECYCLE, RunStop, AcceptedResult)
#: The hub has the workbench remove the folder of a run that ended done or cancelled.
RUN_FOLDER_REMOVE = Method(
    "run.folder.remove",
    Scope.INSTANCE_LIFECYCLE,
    RunFolderRemoveCommand,
    RunFolderRemoveResult,
)
#: The hub runs a line's intake tool on the line's workbench.
INTAKE_RUN = Method("intake.run", Scope.INSTANCE_LIFECYCLE, IntakeRunCommand, IntakeRunResult)
#: The hub reads a file of a workbench's workspace for the owner of one of its lines.
WORKSPACE_FILE_READ = Method(
    "workspace.file.read",
    Scope.INSTANCE_LIFECYCLE,
    WorkbenchFileReadCommand,
    WorkbenchFileReadResult,
)
#: The hub lists a directory of a workbench's workspace for the owner of one of its lines.
WORKSPACE_DIRECTORY_LIST = Method(
    "workspace.directory.list",
    Scope.INSTANCE_LIFECYCLE,
    WorkbenchDirectoryListCommand,
    WorkbenchDirectoryListResult,
)
#: The hub runs a shell read in a workbench's workspace for the owner of one of its lines.
WORKSPACE_COMMAND_RUN = Method(
    "workspace.command.run",
    Scope.INSTANCE_LIFECYCLE,
    WorkbenchCommandRunCommand,
    WorkbenchCommandRunResult,
)
#: The hub reads an attempt's transcript from the workbench that ran it.
RUN_TRANSCRIPT_READ = Method(
    "run.transcript.read",
    Scope.INSTANCE_LIFECYCLE,
    FactoryRunTranscriptCommand,
    FactoryRunTranscript,
)
#: The hub starts a turn on a new thread for the home instance, which is that turn's origin.
THREAD_ASK = Method("thread.ask", Scope.INSTANCE_LIFECYCLE, ThreadAskCommand, AcceptedResult)

ROUTINE_LIST = Method("routine.list", Scope.INSTANCE_READ, RoutineListCommand, RoutineListResult)
ROUTINE_RUN = Method("routine.run", Scope.INSTANCE_ADMIN, RoutineRunCommand, AcceptedResult)
REMINDER_LIST = Method(
    "reminder.list", Scope.INSTANCE_READ, ReminderListCommand, ReminderListResult
)
REMINDER_CREATE = Method(
    "reminder.create", Scope.INSTANCE_ADMIN, ReminderCreateCommand, ReminderSummary
)
REMINDER_UPDATE = Method(
    "reminder.update", Scope.INSTANCE_ADMIN, ReminderUpdateCommand, ReminderSummary
)
REMINDER_CANCEL = Method(
    "reminder.cancel", Scope.INSTANCE_ADMIN, ReminderCancelCommand, ReminderSummary
)
ROUTINE_READ = Method("routine.read", Scope.INSTANCE_READ, RoutineReadCommand, RoutineFile)
ROUTINE_WRITE = Method("routine.write", Scope.INSTANCE_ADMIN, RoutineWriteCommand, RoutineFile)
ROUTINE_SET_ENABLED = Method(
    "routine.set_enabled", Scope.INSTANCE_ADMIN, RoutineSetEnabledCommand, RoutineFile
)
ROUTINE_DELETE = Method(
    "routine.delete", Scope.INSTANCE_ADMIN, RoutineDeleteCommand, RoutineDeleteResult
)
ROUTINE_RENAME = Method("routine.rename", Scope.INSTANCE_ADMIN, RoutineRenameCommand, RoutineFile)
ROUTINE_GRANT_LIST = Method(
    "routine.grant.list", Scope.INSTANCE_READ, RoutineGrantListCommand, RoutineGrantListResult
)
#: Grants a routine its own code step, and answers with the routine's grants.
ROUTINE_GRANT_ADD = Method(
    "routine.grant.add", Scope.INSTANCE_ADMIN, RoutineGrantAddCommand, RoutineGrantListResult
)
#: Answers with the routine's grants that remain.
ROUTINE_GRANT_REVOKE = Method(
    "routine.grant.revoke", Scope.INSTANCE_ADMIN, RoutineGrantRevokeCommand, RoutineGrantListResult
)
PROMPT_GET = Method("prompt.get", Scope.INSTANCE_READ, PromptGetCommand, PromptResult)
PROMPT_SET = Method("prompt.set", Scope.INSTANCE_ADMIN, PromptSetCommand, PromptResult)
MANIFEST_GET = Method("manifest.get", Scope.INSTANCE_READ, ManifestGetCommand, ManifestResult)
MANIFEST_SET = Method("manifest.set", Scope.INSTANCE_ADMIN, ManifestSetCommand, ManifestResult)
PERMISSIONS_GET = Method(
    "permissions.get", Scope.INSTANCE_READ, PermissionsGetCommand, PermissionsResult
)
PERMISSIONS_SET = Method(
    "permissions.set", Scope.INSTANCE_ADMIN, PermissionsSetCommand, PermissionsResult
)
MEMORY_LIST = Method("memory.list", Scope.INSTANCE_READ, MemoryListCommand, MemoryListResult)
MEMORY_SEARCH = Method(
    "memory.search", Scope.INSTANCE_READ, MemorySearchCommand, MemorySearchResult
)
MEMORY_OPEN = Method("memory.open", Scope.INSTANCE_READ, MemoryOpenCommand, MemoryOpenResult)
MEMORY_ADD = Method("memory.add", Scope.INSTANCE_ADMIN, MemoryAddCommand, MemoryWriteResult)
MEMORY_CORRECT = Method(
    "memory.correct", Scope.INSTANCE_ADMIN, MemoryCorrectCommand, MemoryWriteResult
)
MEMORY_FORGET = Method(
    "memory.forget", Scope.INSTANCE_ADMIN, MemoryForgetCommand, MemoryForgetResult
)
MEMORY_STANDING_SET = Method(
    "memory.standing.set", Scope.INSTANCE_ADMIN, MemoryStandingSetCommand, MemoryWriteResult
)
PROFILE_GET = Method("profile.get", Scope.INSTANCE_READ, ProfileGetCommand, ProfileResult)
PROFILE_SET = Method("profile.set", Scope.INSTANCE_ADMIN, ProfileSetCommand, ProfileResult)
CONFIG_HISTORY = Method(
    "config.history", Scope.INSTANCE_READ, ConfigHistoryCommand, ConfigHistoryResult
)
SKILL_LIST = Method("skill.list", Scope.INSTANCE_READ, SkillListCommand, SkillListResult)
SKILL_READ = Method("skill.read", Scope.INSTANCE_READ, SkillReadCommand, SkillResult)
SKILL_WRITE = Method("skill.write", Scope.INSTANCE_ADMIN, SkillWriteCommand, SkillResult)
SKILL_CUSTOMIZE = Method(
    "skill.customize", Scope.INSTANCE_ADMIN, SkillCustomizeCommand, SkillResult
)
SKILL_DELETE = Method("skill.delete", Scope.INSTANCE_ADMIN, SkillDeleteCommand, SkillListResult)
TOOL_LIST = Method("tool.list", Scope.INSTANCE_READ, ToolListCommand, ToolListResult)
#: Answers with the instance's tools.
TOOL_READ_ONLY_SET = Method(
    "tool.read_only.set", Scope.INSTANCE_ADMIN, ToolReadOnlySetCommand, ToolListResult
)
VIEW_LIST = Method("view.list", Scope.INSTANCE_READ, ViewListCommand, ViewListResult)
VIEW_GET = Method("view.get", Scope.INSTANCE_READ, ViewGetCommand, View)
VIEW_SUBSCRIBE = Subscription("view.subscribe", Scope.INSTANCE_READ, ViewSubscribeCommand, View)
VIEW_WRITE = Method("view.write", Scope.INSTANCE_ADMIN, ViewWriteCommand, ViewListResult)
VIEW_DELETE = Method("view.delete", Scope.INSTANCE_ADMIN, ViewDeleteCommand, ViewListResult)
VIEW_ERRORS_SET = Method("view.errors.set", Scope.INSTANCE_ADMIN, ViewErrorsSetCommand, View)

INSTANCE_CREATE = Method(
    "instance.create", Scope.HUB_ADMIN, InstanceCreateCommand, LifecycleOperationResult
)
INSTANCE_START = Method(
    "instance.start", Scope.HUB_ADMIN, InstanceStartCommand, LifecycleOperationResult
)
INSTANCE_STOP = Method(
    "instance.stop", Scope.HUB_ADMIN, InstanceStopCommand, LifecycleOperationResult
)
INSTANCE_RECREATE = Method(
    "instance.recreate", Scope.HUB_ADMIN, InstanceRecreateCommand, LifecycleOperationResult
)
INSTANCE_REMOVE = Method(
    "instance.remove", Scope.HUB_ADMIN, InstanceRemoveCommand, LifecycleOperationResult
)
INSTANCE_RESTORE = Method(
    "instance.restore", Scope.HUB_ADMIN, InstanceRestoreCommand, LifecycleOperationResult
)
INSTANCE_DELETE_PREVIEW = Method(
    "instance.delete.preview",
    Scope.HUB_READ,
    InstanceDeletePreviewCommand,
    InstanceDeletePreviewResult,
)
INSTANCE_DELETE = Method(
    "instance.delete", Scope.HUB_ADMIN, InstanceDeleteCommand, LifecycleOperationResult
)
INSTANCE_UPDATE = Method(
    "instance.update", Scope.HUB_UPDATE, InstanceUpdateCommand, LifecycleOperationResult
)
INSTANCE_SECRETS_SET = Method(
    "instance.secrets.set", Scope.HUB_ADMIN, InstanceSecretsSetCommand, LifecycleOperationResult
)
INSTANCE_ADOPT_PREVIEW = Method(
    "instance.adopt.preview",
    Scope.HUB_READ,
    InstanceAdoptPreviewCommand,
    InstanceAdoptPreviewResult,
)
INSTANCE_ADOPT = Method(
    "instance.adopt", Scope.HUB_ADMIN, InstanceAdoptCommand, LifecycleOperationResult
)
INSTANCE_LIST = Method("instance.list", Scope.HUB_READ, InstanceListCommand, InstanceListResult)
INSTANCE_STATUS = Method(
    "instance.status", Scope.HUB_READ, InstanceStatusCommand, InstanceStatusResult
)
INSTANCE_LOGS = Method("instance.logs", Scope.HUB_READ, InstanceLogsCommand, InstanceLogsResult)
INSTANCE_RELAY_READ = Method(
    "instance.relay.read", Scope.HUB_HOME, InstanceRelayReadCommand, InstanceRelayReadResult
)
HUB_WRITE = Method("hub.write", Scope.HUB_HOME, HubWriteCommand, HubWriteResult)
INSTANCE_LOGIN_START = Method(
    "instance.login.start", Scope.HUB_ADMIN, InstanceLoginStartCommand, LifecycleOperationResult
)
INSTANCE_MCP_SIGN_IN_START = Method(
    "instance.mcp_sign_in.start",
    Scope.HUB_ADMIN,
    InstanceMcpSignInStartCommand,
    McpSignInStartResult,
)
INSTANCE_MCP_SIGN_OUT = Method(
    "instance.mcp_sign_in.sign_out", Scope.HUB_ADMIN, InstanceMcpSignOutCommand, McpSignInSetup
)
WORKBENCH_CREATE = Method(
    "workbench.create", Scope.HUB_ADMIN, WorkbenchCreateCommand, WorkbenchCreateResult
)
WORKBENCH_LIST = Method("workbench.list", Scope.HUB_READ, WorkbenchListCommand, WorkbenchListResult)
WORKBENCH_GET = Method("workbench.get", Scope.HUB_READ, WorkbenchGetCommand, Workbench)
WORKBENCH_START = Method(
    "workbench.start", Scope.HUB_ADMIN, WorkbenchStartCommand, WorkbenchOperationResult
)
WORKBENCH_STOP = Method(
    "workbench.stop", Scope.HUB_ADMIN, WorkbenchStopCommand, WorkbenchOperationResult
)
WORKBENCH_DELETE = Method(
    "workbench.delete", Scope.HUB_ADMIN, WorkbenchDeleteCommand, WorkbenchOperationResult
)
WORKBENCH_RECREATE = Method(
    "workbench.recreate", Scope.HUB_ADMIN, WorkbenchRecreateCommand, WorkbenchOperationResult
)
WORKBENCH_UPDATE = Method(
    "workbench.update", Scope.HUB_UPDATE, WorkbenchUpdateCommand, WorkbenchOperationResult
)
WORKBENCH_REMOVE = Method(
    "workbench.remove", Scope.HUB_ADMIN, WorkbenchRemoveCommand, WorkbenchOperationResult
)
WORKBENCH_RESTORE = Method(
    "workbench.restore", Scope.HUB_ADMIN, WorkbenchRestoreCommand, WorkbenchOperationResult
)
WORKBENCH_SECRETS_SET = Method(
    "workbench.secrets.set", Scope.HUB_ADMIN, WorkbenchSecretsSetCommand, WorkbenchOperationResult
)
WORKBENCH_LOGIN_START = Method(
    "workbench.login.start",
    Scope.HUB_ADMIN,
    WorkbenchLoginStartCommand,
    WorkbenchOperationResult,
)
WORKBENCH_LOGIN_ADD = Method(
    "workbench.login.add", Scope.HUB_ADMIN, WorkbenchLoginAddCommand, Workbench
)
WORKBENCH_COMMANDS_SET = Method(
    "workbench.commands.set", Scope.HUB_ADMIN, WorkbenchCommandsSetCommand, Workbench
)
WORKBENCH_PICKS_GET = Method(
    "workbench.picks.get", Scope.HUB_READ, WorkbenchPicksGetCommand, WorkbenchPicksResult
)
WORKBENCH_PICKS_SET = Method(
    "workbench.picks.set", Scope.HUB_ADMIN, WorkbenchPicksSetCommand, WorkbenchPicksResult
)
LINE_SETUP = Method("line.setup", Scope.HUB_ADMIN, LineSetupCommand, LineSetupResult)
LINE_SETUP_DESCRIBE = Method(
    "line.setup.describe", Scope.HUB_READ, LineSetupDescribeCommand, LineSetupDescription
)
LINE_LIST = Method("line.list", Scope.HUB_READ, LineListCommand, LineListResult)
LINE_GET = Method("line.get", Scope.HUB_READ, LineGetCommand, Line)
LINE_UPDATE = Method("line.update", Scope.HUB_ADMIN, LineUpdateCommand, Line)
LINE_OWNER_SET = Method("line.owner.set", Scope.HUB_ADMIN, LineOwnerSetCommand, Line)
LINE_REMOVE = Method("line.remove", Scope.HUB_ADMIN, LineRemoveCommand, LineListResult)
LINE_HAND_IN = Method("line.hand_in", Scope.HUB_ADMIN, LineHandInCommand, FactoryRun)
LINE_INTAKE = Method("line.intake", Scope.LINE_INTAKE, LineIntakeCommand, LineIntakeResult)
LINE_OWNED_LIST = Method(
    "line.owned.list", Scope.LINE_OWNER, LineOwnedListCommand, LineOwnedListResult
)
LINE_OWNED_HAND_IN = Method("line.owned.hand_in", Scope.LINE_OWNER, LineHandInCommand, FactoryRun)
WORKBENCH_OWNED_FILE_READ = Method(
    "workbench.owned.file.read",
    Scope.LINE_OWNER,
    WorkbenchFileReadCommand,
    WorkbenchFileReadResult,
)
WORKBENCH_OWNED_DIRECTORY_LIST = Method(
    "workbench.owned.directory.list",
    Scope.LINE_OWNER,
    WorkbenchDirectoryListCommand,
    WorkbenchDirectoryListResult,
)
WORKBENCH_OWNED_COMMAND_RUN = Method(
    "workbench.owned.command.run",
    Scope.LINE_OWNER,
    WorkbenchCommandRunCommand,
    WorkbenchCommandRunResult,
)
WORKBENCH_OWNED_COMMANDS_SET = Method(
    "workbench.owned.commands.set", Scope.LINE_OWNER, WorkbenchCommandsSetCommand, Workbench
)
WORKBENCH_MEMORY_SEARCH = Method(
    "workbench.memory.search",
    Scope.WORKBENCH_MEMORY,
    WorkbenchMemorySearchCommand,
    MemorySearchResult,
)
WORKBENCH_MEMORY_OPEN = Method(
    "workbench.memory.open", Scope.WORKBENCH_MEMORY, WorkbenchMemoryOpenCommand, MemoryOpenResult
)
OPERATION_GET = Method(
    "operation.get",
    Scope.HUB_READ,
    OperationGetCommand,
    OperationGetResult,
    # The update token follows the update it started and reads nothing else (ADR 0057).
    alternative_scope=Scope.HUB_UPDATE,
)
IMAGE_PREPARE = Method("image.prepare", Scope.HUB_ADMIN, ImagePrepareCommand, ImagePrepareResult)
IMAGE_DESCRIBE = Method("image.describe", Scope.HUB_READ, ImageDescribeCommand, DeclaredSetup)
FACTORY_LIST = Method("factory.list", Scope.HUB_READ, FactoryListCommand, FactoryListResult)
FACTORY_GET = Method("factory.get", Scope.HUB_READ, FactoryGetCommand, FactoryResult)
FACTORY_EDIT = Method("factory.edit", Scope.HUB_ADMIN, FactoryEditCommand, FactoryResult)
FACTORY_REMOVE = Method("factory.remove", Scope.HUB_ADMIN, FactoryRemoveCommand, FactoryListResult)
FACTORY_CHECK = Method("factory.check", Scope.HUB_READ, FactoryCheckCommand, FactoryCheckResult)
FACTORY_VERSION_LIST = Method(
    "factory.version.list", Scope.HUB_READ, FactoryVersionListCommand, FactoryVersionListResult
)
FACTORY_VERSION_DIFF = Method(
    "factory.version.diff", Scope.HUB_READ, FactoryVersionDiffCommand, FactoryVersionDiff
)
FACTORY_REVERT = Method("factory.revert", Scope.HUB_ADMIN, FactoryRevertCommand, FactoryResult)
FACTORY_RESET = Method("factory.reset", Scope.HUB_ADMIN, FactoryResetCommand, FactoryResult)
FACTORY_STEP_SAVE = Method(
    "factory.step.save", Scope.HUB_ADMIN, FactoryStepSaveCommand, FactoryResult
)
FACTORY_STEP_ADD = Method("factory.step.add", Scope.HUB_ADMIN, FactoryStepAddCommand, FactoryResult)
FACTORY_STEP_OFF_SET = Method(
    "factory.step.off.set", Scope.HUB_ADMIN, FactoryStepOffSetCommand, FactoryResult
)
FACTORY_STEP_DELETE = Method(
    "factory.step.delete", Scope.HUB_ADMIN, FactoryStepDeleteCommand, FactoryResult
)
FACTORY_STEP_RESET = Method(
    "factory.step.reset", Scope.HUB_ADMIN, FactoryStepResetCommand, FactoryResult
)
FACTORY_OWNED_GET = Method("factory.owned.get", Scope.LINE_OWNER, FactoryGetCommand, FactoryResult)
FACTORY_OWNED_CHANGE_PREVIEW = Method(
    "factory.owned.change.preview",
    Scope.LINE_OWNER,
    FactoryChangePreviewCommand,
    FactoryChangePreview,
)
FACTORY_OWNED_CHANGE = Method(
    "factory.owned.change", Scope.LINE_OWNER, FactoryChangeCommand, FactoryResult
)
FACTORY_RUN_LIST = Method(
    "factory.run.list", Scope.HUB_READ, FactoryRunListCommand, FactoryRunListResult
)
FACTORY_RUN_GET = Method("factory.run.get", Scope.HUB_READ, FactoryRunGetCommand, FactoryRunDetail)
FACTORY_RUN_TRANSCRIPT = Method(
    "factory.run.transcript",
    Scope.HUB_READ,
    FactoryRunTranscriptCommand,
    FactoryRunTranscript,
)
FACTORY_RUN_RETRY = Method("factory.run.retry", Scope.HUB_ADMIN, FactoryRunRetryCommand, FactoryRun)
FACTORY_RUN_SEND_BACK = Method(
    "factory.run.send_back", Scope.HUB_ADMIN, FactoryRunSendBackCommand, FactoryRun
)
FACTORY_RUN_APPROVE = Method(
    "factory.run.approve", Scope.HUB_ADMIN, FactoryRunApproveCommand, FactoryRun
)
FACTORY_RUN_ANSWER = Method(
    "factory.run.answer", Scope.HUB_ADMIN, FactoryRunAnswerCommand, FactoryRun
)
FACTORY_RUN_TAKEOVER_FINISH = Method(
    "factory.run.takeover.finish", Scope.HUB_ADMIN, FactoryRunTakeoverFinishCommand, FactoryRun
)
FACTORY_RUN_CANCEL = Method(
    "factory.run.cancel", Scope.HUB_ADMIN, FactoryRunCancelCommand, FactoryRun
)
FACTORY_RUN_SUBSCRIBE = Subscription(
    "factory.run.subscribe", Scope.HUB_READ, FactoryRunSubscribeCommand, FactoryRun
)
LIBRARY_LIST = Method("library.list", Scope.HUB_READ, LibraryListCommand, LibraryListResult)
LIBRARY_SKILL_READ = Method(
    "library.skill.read", Scope.HUB_READ, LibrarySkillReadCommand, SkillResult
)
LIBRARY_SKILL_FILE_READ = Method(
    "library.skill.file.read", Scope.HUB_READ, LibrarySkillFileReadCommand, SkillFileResult
)
LIBRARY_SKILL_WRITE = Method(
    "library.skill.write", Scope.HUB_ADMIN, LibrarySkillWriteCommand, SkillResult
)
LIBRARY_SKILL_DELETE = Method(
    "library.skill.delete", Scope.HUB_ADMIN, LibrarySkillDeleteCommand, LibraryListResult
)
LIBRARY_SKILL_CHECK = Method(
    "library.skill.check", Scope.HUB_READ, LibrarySkillCheckCommand, LibrarySkillCheckResult
)
LIBRARY_SKILL_MOVE = Method(
    "library.skill.move", Scope.HUB_ADMIN, LibrarySkillMoveCommand, LibraryListResult
)
#: The hub fetches whatever the address names, a path on the hub included. Only the user and the
#: home instance hold hub:read.
LIBRARY_GIT_PREVIEW = Method(
    "library.git.preview", Scope.HUB_READ, LibraryGitPreviewCommand, LibraryGitPreviewResult
)
LIBRARY_GIT_ADD = Method(
    "library.git.add", Scope.HUB_ADMIN, LibraryGitAddCommand, LibraryGitAddResult
)
LIBRARY_MCP_SERVER_READ = Method(
    "library.mcp_server.read", Scope.HUB_READ, LibraryMcpServerReadCommand, McpServerResult
)
LIBRARY_MCP_SERVER_WRITE = Method(
    "library.mcp_server.write", Scope.HUB_ADMIN, LibraryMcpServerWriteCommand, McpServerResult
)
LIBRARY_MCP_SERVER_DELETE = Method(
    "library.mcp_server.delete", Scope.HUB_ADMIN, LibraryMcpServerDeleteCommand, LibraryListResult
)
MCP_REGISTRY_SEARCH = Method(
    "mcp_registry.search", Scope.HUB_READ, McpRegistrySearchCommand, McpRegistrySearchResult
)
INSTANCE_PICKS_GET = Method(
    "instance.picks.get", Scope.HUB_READ, InstancePicksGetCommand, InstancePicksResult
)
INSTANCE_PICKS_SET = Method(
    "instance.picks.set", Scope.HUB_ADMIN, InstancePicksSetCommand, InstancePicksResult
)
INSTANCE_TOOLSET_GET = Method(
    "instance.toolset.get", Scope.HUB_READ, InstanceToolsetGetCommand, InstanceToolsetResult
)
INSTANCE_TOOL_STATES_SET = Method(
    "instance.tool_states.set",
    Scope.HUB_ADMIN,
    InstanceToolStatesSetCommand,
    InstanceToolsetResult,
)
HUB_SECRET_LIST = Method(
    "hub.secret.list", Scope.HUB_READ, HubSecretListCommand, HubSecretListResult
)
HUB_SECRET_SET = Method("hub.secret.set", Scope.HUB_ADMIN, HubSecretSetCommand, HubSecretSetResult)
HUB_SECRET_DELETE = Method(
    "hub.secret.delete", Scope.HUB_ADMIN, HubSecretDeleteCommand, HubSecretDeleteResult
)
#: The same time range and bucket size as stats.get, asked of every running instance.
STATS_SUMMARY = Method("stats.summary", Scope.HUB_READ, StatsGetCommand, StatsSummaryResult)
STATS_RUNS = Method("stats.runs", Scope.HUB_READ, StatsRunsCommand, StatsRunsResult)
CHANNEL_KINDS = Method("channel.kinds", Scope.HUB_ADMIN, ChannelKindsCommand, ChannelKindsResult)
CHANNEL_LIST = Method("channel.list", Scope.HUB_READ, ChannelListCommand, ChannelListResult)
CHANNEL_CREATE = Method("channel.create", Scope.HUB_ADMIN, ChannelCreateCommand, Channel)
CHANNEL_UPDATE = Method("channel.update", Scope.HUB_ADMIN, ChannelUpdateCommand, Channel)
CHANNEL_DELETE = Method("channel.delete", Scope.HUB_ADMIN, ChannelDeleteCommand, ChannelListResult)
CHANNEL_TEST = Method("channel.test", Scope.HUB_ADMIN, ChannelTestCommand, Channel)
CHANNEL_MUTE = Method("channel.mute", Scope.HUB_ADMIN, ChannelMuteCommand, Channel)
CHANNEL_UNMUTE = Method("channel.unmute", Scope.HUB_ADMIN, ChannelMuteCommand, Channel)
NOTIFICATION_RAISE = Method(
    "notification.raise",
    Scope.NOTIFICATION_RAISE,
    NotificationRaiseCommand,
    NotificationRaiseResult,
)
MCP_ROUTE = Method("mcp.route", Scope.MCP_ROUTE, McpRouteCommand, McpRouteResult)
BROWSER_OPEN = Method("browser.open", Scope.BROWSER_OPEN, BrowserOpenCommand, BrowserOpenResult)
BROWSER_RUN = Method("browser.run", Scope.BROWSER_OPEN, BrowserRunCommand, BrowserPage)
BROWSER_SNAPSHOT = Method(
    "browser.snapshot", Scope.BROWSER_OPEN, BrowserSnapshotCommand, BrowserPageRead
)
BROWSER_TEXT = Method("browser.text", Scope.BROWSER_OPEN, BrowserTextCommand, BrowserPageRead)
BROWSER_SCREENSHOT = Method(
    "browser.screenshot", Scope.BROWSER_OPEN, BrowserScreenshotCommand, BrowserScreenshot
)
BROWSER_CLOSE = Method("browser.close", Scope.BROWSER_OPEN, BrowserCloseCommand, BrowserCloseResult)
BROWSER_PROFILES = Method(
    "browser.profiles", Scope.BROWSER_OPEN, BrowserProfilesCommand, BrowserProfileListResult
)
BROWSER_PROFILE_SAVE = Method(
    "browser.profile.save", Scope.BROWSER_OPEN, BrowserProfileSaveCommand, BrowserProfile
)
BROWSER_PROFILE_LIST = Method(
    "browser.profile.list", Scope.HUB_READ, BrowserProfileListCommand, BrowserProfileListResult
)
#: Answers with the instance's profiles.
BROWSER_PROFILE_RENAME = Method(
    "browser.profile.rename",
    Scope.HUB_ADMIN,
    BrowserProfileRenameCommand,
    BrowserProfileListResult,
)
#: Answers with the instance's profiles.
BROWSER_PROFILE_DELETE = Method(
    "browser.profile.delete",
    Scope.HUB_ADMIN,
    BrowserProfileDeleteCommand,
    BrowserProfileListResult,
)
BROWSER_VAULT = Method(
    "browser.vault", Scope.BROWSER_OPEN, BrowserVaultCommand, VaultEntryListResult
)
BROWSER_VAULT_LIST = Method(
    "browser.vault.list", Scope.HUB_READ, VaultEntryListCommand, VaultEntryListResult
)
#: Answers with the instance's vault entries.
BROWSER_VAULT_ADD = Method(
    "browser.vault.add", Scope.HUB_ADMIN, VaultEntryAddCommand, VaultEntryListResult
)
#: Answers with the instance's vault entries.
BROWSER_VAULT_EDIT = Method(
    "browser.vault.edit", Scope.HUB_ADMIN, VaultEntryEditCommand, VaultEntryListResult
)
#: Answers with the instance's vault entries.
BROWSER_VAULT_DELETE = Method(
    "browser.vault.delete", Scope.HUB_ADMIN, VaultEntryDeleteCommand, VaultEntryListResult
)
NOTIFICATION_LIST = Method(
    "notification.list", Scope.HUB_ADMIN, NotificationListCommand, NotificationListResult
)
NOTIFICATION_REPLY = Method(
    "notification.reply", Scope.HUB_ADMIN, NotificationReplyCommand, NotificationReply
)

METHODS = (
    THREAD_CREATE,
    THREAD_LIST,
    THREAD_RENAME,
    THREAD_ARCHIVE,
    THREAD_COMPACT,
    THREAD_CONTEXT_GET,
    THREAD_UNARCHIVE,
    THREAD_MODE_SET,
    THREAD_TURN_START,
    THREAD_TURN_DIFF,
    THREAD_TURN_REVERT,
    THREAD_TURN_REVERT_PREVIEW,
    THREAD_TURN_LIST,
    THREAD_TURN_TARGET_LIST,
    THREAD_TURN_INTERRUPT,
    THREAD_TURN_RATE,
    THREAD_APPROVAL_RESPOND,
    THREAD_TAKEOVER_INPUT,
    THREAD_TAKEOVER_FINISH,
    THREAD_TAKEOVER_RESUME,
    BROWSER_TAKEOVER_INPUT,
    BROWSER_TAKEOVER_FINISH,
    UPLOAD_PUT,
    UPLOAD_GET,
    USAGE_GET,
    STATS_GET,
    INSTANCE_PROBE,
    INSTANCE_DRAIN,
    STEP_RUN,
    RUN_STOPPED,
    RUN_FOLDER_REMOVE,
    INTAKE_RUN,
    WORKSPACE_FILE_READ,
    WORKSPACE_DIRECTORY_LIST,
    WORKSPACE_COMMAND_RUN,
    RUN_TRANSCRIPT_READ,
    THREAD_ASK,
    ROUTINE_LIST,
    ROUTINE_RUN,
    REMINDER_LIST,
    REMINDER_CREATE,
    REMINDER_UPDATE,
    REMINDER_CANCEL,
    ROUTINE_READ,
    ROUTINE_WRITE,
    ROUTINE_SET_ENABLED,
    ROUTINE_DELETE,
    ROUTINE_RENAME,
    ROUTINE_GRANT_LIST,
    ROUTINE_GRANT_ADD,
    ROUTINE_GRANT_REVOKE,
    PROMPT_GET,
    PROMPT_SET,
    MANIFEST_GET,
    MANIFEST_SET,
    PERMISSIONS_GET,
    PERMISSIONS_SET,
    CONFIG_HISTORY,
    MEMORY_LIST,
    MEMORY_SEARCH,
    MEMORY_OPEN,
    MEMORY_ADD,
    MEMORY_CORRECT,
    MEMORY_FORGET,
    MEMORY_STANDING_SET,
    PROFILE_GET,
    PROFILE_SET,
    SKILL_LIST,
    SKILL_READ,
    SKILL_WRITE,
    SKILL_CUSTOMIZE,
    SKILL_DELETE,
    TOOL_LIST,
    TOOL_READ_ONLY_SET,
    VIEW_LIST,
    VIEW_GET,
    VIEW_WRITE,
    VIEW_DELETE,
    VIEW_ERRORS_SET,
    INSTANCE_CREATE,
    INSTANCE_START,
    INSTANCE_STOP,
    INSTANCE_RECREATE,
    INSTANCE_REMOVE,
    INSTANCE_RESTORE,
    INSTANCE_DELETE_PREVIEW,
    INSTANCE_DELETE,
    INSTANCE_UPDATE,
    INSTANCE_SECRETS_SET,
    INSTANCE_ADOPT_PREVIEW,
    INSTANCE_ADOPT,
    INSTANCE_LIST,
    INSTANCE_STATUS,
    INSTANCE_LOGS,
    INSTANCE_RELAY_READ,
    HUB_WRITE,
    INSTANCE_LOGIN_START,
    INSTANCE_MCP_SIGN_IN_START,
    INSTANCE_MCP_SIGN_OUT,
    WORKBENCH_CREATE,
    WORKBENCH_LIST,
    WORKBENCH_GET,
    WORKBENCH_START,
    WORKBENCH_STOP,
    WORKBENCH_DELETE,
    WORKBENCH_RECREATE,
    WORKBENCH_UPDATE,
    WORKBENCH_REMOVE,
    WORKBENCH_RESTORE,
    WORKBENCH_SECRETS_SET,
    WORKBENCH_LOGIN_START,
    WORKBENCH_LOGIN_ADD,
    WORKBENCH_COMMANDS_SET,
    WORKBENCH_PICKS_GET,
    WORKBENCH_PICKS_SET,
    LINE_SETUP,
    LINE_SETUP_DESCRIBE,
    LINE_LIST,
    LINE_GET,
    LINE_UPDATE,
    LINE_OWNER_SET,
    LINE_REMOVE,
    LINE_HAND_IN,
    LINE_INTAKE,
    LINE_OWNED_LIST,
    LINE_OWNED_HAND_IN,
    WORKBENCH_OWNED_FILE_READ,
    WORKBENCH_OWNED_DIRECTORY_LIST,
    WORKBENCH_OWNED_COMMAND_RUN,
    WORKBENCH_OWNED_COMMANDS_SET,
    WORKBENCH_MEMORY_SEARCH,
    WORKBENCH_MEMORY_OPEN,
    OPERATION_GET,
    IMAGE_PREPARE,
    IMAGE_DESCRIBE,
    FACTORY_LIST,
    FACTORY_GET,
    FACTORY_CHECK,
    FACTORY_EDIT,
    FACTORY_REMOVE,
    FACTORY_VERSION_LIST,
    FACTORY_VERSION_DIFF,
    FACTORY_REVERT,
    FACTORY_RESET,
    FACTORY_STEP_SAVE,
    FACTORY_STEP_ADD,
    FACTORY_STEP_OFF_SET,
    FACTORY_STEP_RESET,
    FACTORY_STEP_DELETE,
    FACTORY_OWNED_GET,
    FACTORY_OWNED_CHANGE_PREVIEW,
    FACTORY_OWNED_CHANGE,
    FACTORY_RUN_LIST,
    FACTORY_RUN_GET,
    FACTORY_RUN_TRANSCRIPT,
    FACTORY_RUN_RETRY,
    FACTORY_RUN_SEND_BACK,
    FACTORY_RUN_APPROVE,
    FACTORY_RUN_ANSWER,
    FACTORY_RUN_TAKEOVER_FINISH,
    FACTORY_RUN_CANCEL,
    LIBRARY_LIST,
    LIBRARY_SKILL_READ,
    LIBRARY_SKILL_FILE_READ,
    LIBRARY_SKILL_WRITE,
    LIBRARY_SKILL_DELETE,
    LIBRARY_SKILL_CHECK,
    LIBRARY_SKILL_MOVE,
    LIBRARY_GIT_PREVIEW,
    LIBRARY_GIT_ADD,
    LIBRARY_MCP_SERVER_READ,
    LIBRARY_MCP_SERVER_WRITE,
    LIBRARY_MCP_SERVER_DELETE,
    MCP_REGISTRY_SEARCH,
    INSTANCE_PICKS_GET,
    INSTANCE_PICKS_SET,
    INSTANCE_TOOLSET_GET,
    INSTANCE_TOOL_STATES_SET,
    HUB_SECRET_LIST,
    HUB_SECRET_SET,
    HUB_SECRET_DELETE,
    STATS_SUMMARY,
    STATS_RUNS,
    CHANNEL_KINDS,
    CHANNEL_LIST,
    CHANNEL_CREATE,
    CHANNEL_UPDATE,
    CHANNEL_DELETE,
    CHANNEL_TEST,
    CHANNEL_MUTE,
    CHANNEL_UNMUTE,
    NOTIFICATION_RAISE,
    MCP_ROUTE,
    BROWSER_OPEN,
    BROWSER_RUN,
    BROWSER_SNAPSHOT,
    BROWSER_TEXT,
    BROWSER_SCREENSHOT,
    BROWSER_CLOSE,
    BROWSER_PROFILES,
    BROWSER_PROFILE_SAVE,
    BROWSER_PROFILE_LIST,
    BROWSER_PROFILE_RENAME,
    BROWSER_PROFILE_DELETE,
    BROWSER_VAULT,
    BROWSER_VAULT_LIST,
    BROWSER_VAULT_ADD,
    BROWSER_VAULT_EDIT,
    BROWSER_VAULT_DELETE,
    NOTIFICATION_LIST,
    NOTIFICATION_REPLY,
)
SUBSCRIPTIONS = (
    THREAD_SUBSCRIBE,
    FACTORY_RUN_SUBSCRIBE,
    VIEW_SUBSCRIBE,
    THREAD_TAKEOVER_START,
    BROWSER_TAKEOVER_START,
)

#: The hub's own reads, which the home instance makes on its hub route.
HUB_READS = frozenset(method.name for method in METHODS if method.scope is Scope.HUB_READ)

#: The methods of an instance the hub relays to the home instance: reads only.
RELAYED_READS = frozenset(
    method.name
    for method in (
        MEMORY_LIST,
        MEMORY_OPEN,
        THREAD_LIST,
        THREAD_TURN_LIST,
        ROUTINE_LIST,
        ROUTINE_READ,
        USAGE_GET,
        STATS_GET,
        PROMPT_GET,
        MANIFEST_GET,
        PERMISSIONS_GET,
        CONFIG_HISTORY,
    )
)

#: What a result or an item arrives as, by wire name, so a client off the socket parses it once.
RESULT_MODELS: Mapping[str, type[ContractModel]] = {
    method.name: method.result for method in METHODS
} | {subscription.name: subscription.item for subscription in SUBSCRIPTIONS}
#: What a subscription's updates arrive as, by wire name, for the subscriptions that carry them.
UPDATE_MODELS: Mapping[str, type[ContractModel]] = {
    subscription.name: subscription.update
    for subscription in SUBSCRIPTIONS
    if subscription.update is not None
}
