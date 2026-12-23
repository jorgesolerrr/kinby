"""Command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, TextIO
from uuid import UUID

from pydantic import ValidationError

from kinby.cli.client import ContractClient, format_error
from kinby.cli.contract_socket import TOKEN_VARIABLE, InsecureContractUrl, contract_client
from kinby.cli.hub_adopt import adopt_on_hub
from kinby.cli.hub_reads import read_on_hub
from kinby.cli.hub_update import update_on_hub
from kinby.cli.reminders import cancel_reminder, create_reminder, show_reminders, update_reminder
from kinby.cli.repl import render_event, run_repl
from kinby.cli.routines import show_routines
from kinby.contracts import (
    INSTANCE_SCOPES,
    ROUTINE_RUN,
    STATS_GET,
    THREAD_ARCHIVE,
    THREAD_CREATE,
    THREAD_LIST,
    THREAD_SUBSCRIBE,
    THREAD_UNARCHIVE,
    USAGE_GET,
    AccessToken,
    ApprovalRequested,
    ControlToken,
    ErrorCode,
    ErrorEnvelope,
    ModelCallMismatch,
    ReminderCancelCommand,
    ReminderCreateCommand,
    ReminderListCommand,
    ReminderUpdateCommand,
    ReportedRun,
    RoutineName,
    RoutinePayload,
    RoutineRunCommand,
    StatsBucketSize,
    StatsGetCommand,
    StatsSummary,
    ThreadArchiveCommand,
    ThreadCreateCommand,
    ThreadFilter,
    ThreadListCommand,
    ThreadSubscribeCommand,
    ThreadUnarchiveCommand,
    ThreadUsage,
    TokenTotals,
    TurnFailed,
    TurnUsage,
    UsageGetCommand,
    is_turn_closing,
)
from kinby.core.clock import utc_now, utc_today
from kinby.core.contract_server import CONTROL_TOKEN_VARIABLE, ContractServer
from kinby.core.dispatcher import build_dispatcher
from kinby.core.events import EventLog
from kinby.core.pricing import instance_prices, instance_windows
from kinby.core.prompt import assemble_system_prompt
from kinby.core.receiver import Receiver
from kinby.core.redaction import (
    RedactingFormatter,
    SecretRegistry,
    container_secrets,
    environment_secrets,
)
from kinby.core.routing import Dispatcher
from kinby.core.runtime import boot_instance
from kinby.core.runtime_lock import InstanceBusyError, runtime_lock
from kinby.core.session_recalls import SessionAttempt, keep_recall, session_attempt
from kinby.core.threads import ThreadStore
from kinby.database_upgrade import DatabaseUpgradeError
from kinby.instance import (
    PLACEHOLDER_MODEL,
    FeedbackPolicy,
    Instance,
    InstanceExistsError,
    InstanceNotFoundError,
    ManifestError,
    Serve,
    discover_instance,
    init_instance,
    load_instance,
    parse_listen,
)
from kinby.instance.layout import STATE_DIR, WORKSPACE_DIR
from kinby.instance.permissions import load_permissions
from kinby.instance.recap import load_recap_lens
from kinby.memory import (
    GraphStore,
    InvalidNodeId,
    MemoryNodeError,
    NodeId,
    NodeNotFound,
    hits_json,
    open_memory,
)
from kinby.plugins.core import built_in_states, by_state, core_tools
from kinby.plugins.hub import HubRefused, hub_socket
from kinby.plugins.hub_browser import HubBrowser, lends_a_browser
from kinby.plugins.hub_memory import (
    OwnerMemoryUnavailable,
    open_owner_memory,
    reads_owner_memory,
    search_owner_memory,
)
from kinby.plugins.registry import ToolRegistry
from kinby.plugins.skills import load_skills
from kinby.workbench import WorkbenchServer, WorkbenchSteps, prepare_workspace

if TYPE_CHECKING:
    # The hub pulls in the Docker SDK; only the hub command imports it at runtime.
    from kinby.hub import LifecycleRecovery
    from kinby.hub.docker import ResourceLimits


_LOG_FORMAT = "%(levelname)s %(name)s %(message)s"


def _redact_logs(secrets: SecretRegistry) -> None:
    """Have each line kinby logs read redacted of *secrets*."""
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter(secrets, _LOG_FORMAT))


class _CurrentStderr:
    def write(self, message: str) -> int:
        return sys.stderr.write(message)

    def flush(self) -> None:
        sys.stderr.flush()


def _add_instance_selector(parser: argparse.ArgumentParser, help_text: str) -> None:
    parser.add_argument(
        "directory",
        nargs="?",
        help=help_text,
    )
    parser.add_argument(
        "--instance",
        dest="instance_directory",
        help=help_text,
    )


def _print_instance(instance: Instance) -> None:
    manifest = instance.manifest
    print(f"id: {manifest.id}")
    if manifest.persona_name is not None:
        print(f"persona name: {manifest.persona_name}")
    print(f"path: {instance.path}")
    print(f"matching rule: {instance.matching_rule}")
    print("models:")
    print(f"  main: {manifest.models.main}")
    print(f"  recap: {manifest.models.recap}")
    print(f"  embed: {manifest.models.embed or 'not configured'}")
    workspace_status = "present" if manifest.workspace.path.exists() else "missing"
    print(f"workspace: {manifest.workspace.path} ({workspace_status})")
    if manifest.workspace.source is not None:
        print(f"  source: {manifest.workspace.source}")
    instructions = manifest.workspace.conventions.instructions
    skills = manifest.workspace.conventions.skills
    if instructions or skills:
        print("conventions:")
        if instructions:
            print("  instructions:")
            for path in instructions:
                print(f"    {path}")
        if skills:
            print("  skills:")
            for path in skills:
                print(f"    {path}")
    print(f"state dir: {manifest.state_dir}")


def _print_turn_inputs(instance: Instance, today: date) -> None:
    skills, skill_warnings = load_skills(instance)
    sections = assemble_system_prompt(instance, skills, today)
    registry = ToolRegistry(instance.path, tools=instance.manifest.tools)
    discovered_tools, tool_warnings = registry.refresh()
    tools, core_tool_warnings = discovered_tools.with_core(*core_tools(instance, skills))
    tools, _ = by_state(tools, built_in_states(instance.manifest.tools))

    print("tools:")
    for tool in tools.tools:
        access = "write" if tool.write else "read"
        print(f"  {tool.name} ({access}): {tool.source}")
    print("skills:")
    for skill in skills:
        print(f"  {skill.name}: {skill.source}")
    print("prompt sections:")
    for section in sections:
        print(f"  {section.name}: {section.source} ({len(section.text)} characters)")
    recap_lens = load_recap_lens(instance.path)
    if recap_lens.uses_default:
        print(f"recap prompt: {recap_lens.path} (missing, using kinby default)")
    else:
        print(f"recap prompt: {recap_lens.path} ({len(recap_lens.text)} characters)")
    print("warnings:")
    for warning in (*tool_warnings, *core_tool_warnings, *skill_warnings):
        print(f"  {', '.join(warning.sources)}: {warning.message}")


def _token_totals(usage: TokenTotals) -> str:
    return f"input={usage.input_tokens} output={usage.output_tokens} token_usage={usage.total}"


def _context_size(usage: ThreadUsage) -> str:
    if usage.context_size is None:
        return ""
    if usage.window is None:
        return f" context_size={usage.context_size}"
    return f" context_size={usage.context_size} window={usage.window}"


def _turn_token_totals(usage: TurnUsage) -> str:
    return (
        f"input={usage.input_tokens} output={usage.output_tokens} "
        f"cache_read={usage.cache_read_tokens} "
        f"cache_creation={usage.cache_creation_tokens} "
        f"recap_input={usage.recap_input_tokens} "
        f"recap_output={usage.recap_output_tokens} "
        f"compaction_input={usage.compaction_input_tokens} "
        f"compaction_output={usage.compaction_output_tokens} token_usage={usage.total}"
    )


def _delegated_run(reported: ReportedRun) -> str:
    run = reported.run
    line = (
        f"delegated run {reported.timestamp.isoformat()}: source={run.usage_source} "
        f"client={run.client} models={','.join(run.models)} outcome={run.outcome} "
        f"input={run.input_tokens} output={run.output_tokens} "
        f"cache_read={run.cache_read_tokens} cache_creation={run.cache_creation_tokens} "
        f"token_usage={run.total} duration_ms={run.duration_ms} client_turns={run.client_turns}"
    )
    if run.resets_at is None:
        return line
    return f"{line} resets_at={run.resets_at.isoformat()}"


def _usage_command(args: argparse.Namespace) -> UsageGetCommand:
    return UsageGetCommand.model_validate({"since": args.since, "until": args.until})


def _stats_command(args: argparse.Namespace) -> StatsGetCommand:
    return StatsGetCommand.model_validate(
        {"since": args.since, "until": args.until, "by": args.by, "records": True}
    )


def _range_command[Command](build: Callable[[], Command]) -> Command | None:
    try:
        return build()
    except ValidationError:
        print(
            "--since and --until must be ISO 8601 times with a timezone, "
            "for example 2026-08-28T12:00:00Z",
            file=sys.stderr,
        )
        return None


async def _owner_memory(args: argparse.Namespace, attempt: SessionAttempt) -> int:
    """Search or open, through the hub, the memory of the owner of the line whose run's step
    *attempt* this is. An owner that cannot be reached leaves the step to go on without it."""
    try:
        match args.memory_command:
            case "search":
                query = " ".join(args.query)
                print(await search_owner_memory(attempt, query, args.after, args.before))
            case "open":
                print(await open_owner_memory(attempt, NodeId(args.node)))
    except OwnerMemoryUnavailable as exc:
        print(f"{exc} Go on without memory.", file=sys.stderr)
    except HubRefused as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def _load_selected_instance(
    args: argparse.Namespace,
    *,
    model_override: str | None = None,
) -> Instance:
    explicit_directory = args.instance_directory or args.directory
    if explicit_directory:
        return load_instance(Path(explicit_directory), model_override=model_override)
    return discover_instance(model_override=model_override)


def _contract_client(instance: Instance, clock: Callable[[], datetime]) -> ContractClient:
    graph = GraphStore(instance.path, instance.manifest.state_dir)
    dispatcher = build_dispatcher(
        instance.manifest.state_dir,
        permissions=partial(load_permissions, instance),
        prices=partial(instance_prices, instance),
        windows=partial(instance_windows, instance),
        facts=graph.fact_ids,
        live_facts=graph.live_facts,
        clock=clock,
    )
    return _contract_client_for(dispatcher)


def _contract_client_for(dispatcher: Dispatcher) -> ContractClient:
    return ContractClient(dispatcher.dispatch, dispatcher.subscribe, INSTANCE_SCOPES)


async def _show_usage(client: ContractClient, command: UsageGetCommand) -> int:
    result = await client.call(USAGE_GET, command)
    if isinstance(result, ErrorEnvelope):
        print(format_error(result), file=sys.stderr)
        return 1
    for thread in result.threads:
        print(f"thread {thread.thread_id}: {_token_totals(thread)}{_context_size(thread)}")
        for turn in thread.turns:
            print(f"  turn {turn.turn_id}: {_turn_token_totals(turn)}")
            for reported in turn.delegated_runs:
                print(f"    {_delegated_run(reported)}")
    return 0


def _tool_call_counts(counts: dict[str, int]) -> str:
    return ",".join(f"{name}={counts[name]}" for name in sorted(counts))


def _stats_row(label: str, summary: StatsSummary) -> str:
    memory = summary.memory_calls
    return "\t".join(
        (
            label,
            str(summary.completed),
            str(summary.failed),
            str(summary.interrupted),
            str(summary.input_tokens),
            str(summary.output_tokens),
            str(summary.cache_read_tokens),
            str(summary.cache_creation_tokens),
            str(summary.recap_input_tokens),
            str(summary.recap_output_tokens),
            f"{summary.cost:.8f}" if summary.cost is not None else "unknown",
            _tool_call_counts(summary.tool_calls),
            str(memory.search),
            str(memory.open),
            str(memory.remember),
            str(memory.forget),
            str(summary.turns_without_memory),
            str(summary.approvals_requested),
            str(summary.denies.policy),
            str(summary.denies.user),
            str(summary.tool_duration.read_ms),
            str(summary.tool_duration.write_ms),
            _optional_mean(summary.mean_duration_seconds),
            str(summary.good_ratings),
            str(summary.bad_ratings),
            str(summary.navigation.turns),
            _optional_mean(summary.navigation.read_calls),
            _optional_mean(summary.navigation.duration_ms),
            _optional_mean(summary.navigation.tokens_before_first_write),
            _optional_mean(summary.navigation.repeat_opens),
            *(
                str(value)
                for use in summary.subscriptions
                for value in (
                    use.runs,
                    use.input_tokens,
                    use.output_tokens,
                    use.cache_read_tokens,
                    use.cache_creation_tokens,
                    use.duration_ms,
                )
            ),
        )
    )


def _optional_mean(value: float | None) -> str:
    return f"{value:.3f}" if value is not None else "unknown"


def _model_call_mismatch(mismatch: ModelCallMismatch) -> str:
    return (
        f"warning: Model call totals for turn {mismatch.turn_id} "
        f"on thread {mismatch.thread_id} do not match its closing totals."
    )


async def _show_stats(
    client: ContractClient,
    command: StatsGetCommand,
    state_dir: Path,
) -> int:
    result = await client.call(STATS_GET, command)
    if isinstance(result, ErrorEnvelope):
        print(format_error(result), file=sys.stderr)
        return 1
    print(
        "\t".join(
            (
                "bucket",
                "completed",
                "failed",
                "interrupted",
                "input",
                "output",
                "cache read",
                "cache creation",
                "recap input",
                "recap output",
                "cost",
                "tool calls",
                "memory search",
                "memory open",
                "remember",
                "forget",
                "without memory",
                "approvals",
                "policy denies",
                "user denies",
                "read tool ms",
                "write tool ms",
                "mean seconds",
                "good",
                "bad",
                "nav turns",
                "nav reads",
                "nav ms",
                "nav tokens",
                "nav repeats",
                *(
                    f"{use.usage_source} {column}"
                    for use in result.total.subscriptions
                    for column in (
                        "runs",
                        "input",
                        "output",
                        "cache read",
                        "cache creation",
                        "ms",
                    )
                ),
            )
        )
    )
    if result.unpriced_models:
        print(
            f"warning: unpriced models: {', '.join(result.unpriced_models)}",
            file=sys.stderr,
        )
    for mismatch in result.warnings:
        print(_model_call_mismatch(mismatch), file=sys.stderr)
    for bucket in result.buckets:
        print(_stats_row(bucket.start.isoformat(), bucket))
    print(_stats_row("total", result.total))
    for limit in result.limits:
        print(f"limit {limit.usage_source}: resets_at={limit.resets_at.isoformat()}")
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "stats.json").write_text(
        f"{result.model_dump_json(indent=2)}\n",
        encoding="utf-8",
    )
    return 0


def _show_thread(state_dir: Path, thread_id: UUID) -> int:
    events = EventLog(state_dir).thread_events(thread_id)
    if not events and not ThreadStore(state_dir).exists(thread_id):
        print(f'Thread "{thread_id}" was not found.', file=sys.stderr)
        return 1
    for event in events:
        print(event.model_dump_json())
    return 0


@asynccontextmanager
async def _instance_session(
    instance: Instance,
    model_override: str | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> AsyncIterator[ContractClient]:
    async with hub_socket():
        runtime = await boot_instance(instance, model_override=model_override, clock=clock)
        client = _contract_client_for(runtime.dispatcher)
        try:
            yield client
        finally:
            await runtime.stop_after_running_routine()


def _repl_on_server(url: str, thread_id: UUID | None) -> int:
    token = os.environ.get(TOKEN_VARIABLE)
    if not token:
        print(
            f"Set {TOKEN_VARIABLE} to the token the contract server accepts.",
            file=sys.stderr,
        )
        return 1
    return asyncio.run(_run_on_server(url, ControlToken(token), thread_id))


async def _run_on_server(url: str, token: ControlToken, thread_id: UUID | None) -> int:
    """Open the REPL on a contract server, where no manifest says how often to ask for a rating."""
    async with contract_client(url, token) as client:
        opened = await _thread_for_session(client, thread_id)
        if isinstance(opened, ErrorEnvelope):
            print(format_error(opened), file=sys.stderr)
            return 1
        return await run_repl(
            client,
            opened,
            feedback=FeedbackPolicy.EVERY_TURN,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
        )


async def _run_instance(
    instance: Instance,
    *,
    model_override: str | None = None,
    thread_id: UUID | None = None,
) -> int:
    async with _instance_session(instance, model_override) as client:
        opened = await _thread_for_session(client, thread_id)
        if isinstance(opened, ErrorEnvelope):
            print(format_error(opened), file=sys.stderr)
            return 1
        return await run_repl(
            client,
            opened,
            feedback=instance.manifest.feedback.ask,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
        )


async def _serve_instance(instance: Instance) -> int:
    async with hub_socket():
        loop = asyncio.get_running_loop()
        stopping = asyncio.Event()
        shutdown_signals = (signal.SIGINT, signal.SIGTERM)
        for shutdown_signal in shutdown_signals:
            loop.add_signal_handler(shutdown_signal, stopping.set)
        runtime = None
        receiver = None
        try:
            runtime = await boot_instance(instance)
            if instance.manifest.serve is not None:
                receiver = Receiver(
                    instance.manifest.serve,
                    runtime.scheduler,
                    instance,
                    ContractServer.from_environment(runtime.dispatcher),
                )
                address = await receiver.start()
                print(f"listen: {address.host}:{address.port}", flush=True)
            client = _contract_client_for(runtime.dispatcher)
            status = await show_routines(client, sys.stdout, sys.stderr)
            if status:
                return status
            await stopping.wait()
            return 0
        finally:
            # The runtime first: a turn it is finishing may still need an approval response,
            # and the hub may be waiting on the drain it asked for over the same server.
            if runtime is not None:
                await runtime.stop_interrupting_running_routine()
            if receiver is not None:
                await receiver.stop()
            for shutdown_signal in shutdown_signals:
                loop.remove_signal_handler(shutdown_signal)


async def _serve_workbench(
    listen: Serve, token: ControlToken, directory: Path, secrets: SecretRegistry
) -> int:
    async with hub_socket():
        loop = asyncio.get_running_loop()
        stopping = asyncio.Event()
        shutdown_signals = (signal.SIGINT, signal.SIGTERM)
        for shutdown_signal in shutdown_signals:
            loop.add_signal_handler(shutdown_signal, stopping.set)
        browser = HubBrowser() if lends_a_browser() else None
        server = WorkbenchServer(
            listen, token, WorkbenchSteps(directory, browser=browser, secrets=secrets)
        )
        try:
            address = await server.start()
            print(f"listen: {address.host}:{address.port}", flush=True)
            await stopping.wait()
            return 0
        finally:
            await server.stop()
            for shutdown_signal in shutdown_signals:
                loop.remove_signal_handler(shutdown_signal)


#: The container kinds whose limits `kinby hub` takes, by the ResourceLimits field each sets.
_LIMITED_CONTAINERS = {
    "instance": "instances",
    "workbench": "workbenches",
    "browser": "the browser service",
    "setup": "setup and inspection containers",
}
_MEMORY_LIMIT = re.compile(r"[1-9][0-9]*[bkmg]?", re.IGNORECASE)


def _memory_limit(value: str) -> str:
    if _MEMORY_LIMIT.fullmatch(value) is None:
        raise argparse.ArgumentTypeError(
            f"memory limit {value!r} is not a whole number of b, k, m or g, such as 2g"
        )
    return value


def _pids_limit(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"process limit {value!r} is not a positive whole number")
    return int(value)


def _resource_limits(args: argparse.Namespace) -> ResourceLimits:
    """The built-in limits, with each one a flag or its environment variable sets instead."""
    from kinby.hub.docker import BUILT_IN_LIMITS, ContainerLimits, ResourceLimits

    return ResourceLimits(
        **{
            kind: ContainerLimits(
                memory=getattr(args, f"{kind}_memory") or getattr(BUILT_IN_LIMITS, kind).memory,
                pids=getattr(args, f"{kind}_pids") or getattr(BUILT_IN_LIMITS, kind).pids,
            )
            for kind in _LIMITED_CONTAINERS
        }
    )


async def _run_hub(
    directory: Path,
    source_directory: Path,
    docker_host_directory: Path,
    network: str,
    listen: Serve,
    web_app: Path | None,
    private_url: str,
    public_url: str | None,
    browser_image: str | None,
    browser_network: str,
    browser_cap: int,
    limits: ResourceLimits,
) -> int:
    from docker.errors import DockerException

    from kinby.hub import HubContractServer, build_docker_hub
    from kinby.hub.service import HubAlreadyRunning

    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    shutdown_signals = (signal.SIGINT, signal.SIGTERM)
    for shutdown_signal in shutdown_signals:
        loop.add_signal_handler(shutdown_signal, stopping.set)
    redaction = SecretRegistry()
    _redact_logs(redaction)
    server = None
    try:
        try:
            hub = await asyncio.to_thread(
                build_docker_hub,
                directory,
                source_directory,
                docker_host_directory,
                network=network,
                private_url=private_url,
                public_url=public_url,
                browser_image=browser_image,
                browser_network=browser_network,
                browser_cap=browser_cap,
                redaction=redaction,
                limits=limits,
            )
        except (DockerException, HubAlreadyRunning, DatabaseUpgradeError) as exc:
            print(f"Unable to start the Docker-backed hub: {exc}", file=sys.stderr)
            return 1
        print(f"hub id: {hub.registry.hub_id()}")
        print(f"directory: {hub.directory}")
        _announce(hub.access.issue())
        _announce_recovery(await hub.recover())
        server = HubContractServer(
            hub.dispatcher, hub.access, hub, hub.replies, hub.mcp_sign_ins, web_app
        )
        address = await server.start(listen)
        print(f"listen: {address.host}:{address.port}")
        await stopping.wait()
        return 0
    finally:
        if server is not None:
            await server.stop()
        for shutdown_signal in shutdown_signals:
            loop.remove_signal_handler(shutdown_signal)


def _announce_recovery(recovery: LifecycleRecovery) -> None:
    """Print what this hub found for each managed instance, what it does not own, and the home
    instance it creates."""
    for instance in recovery.instances:
        print(f"recovered: {instance.instance_id} {instance.state.value}: {instance.detail}")
    for runtime_id in recovery.unknown_containers:
        print(f"unowned container: {runtime_id}")
    if recovery.home is not None:
        print(f"home instance: creating {recovery.home.instance_id}")


def _announce(token: AccessToken | None) -> None:
    """Print a newly generated access token once. A hub that already has one prints nothing."""
    if token is None:
        return
    print("This hub's access token is shown once. Store it now:")
    # A container's stdout is a pipe, which Python buffers until the hub exits.
    print(f"access token: {token}", flush=True)


def _set_signal_alias(directory: Path, instance_id: str) -> int:
    """Adoption keeps a webhook URL working by claiming the hub's public signal path."""
    from kinby.hub import HubRegistry

    try:
        HubRegistry(directory).set_signal_alias(UUID(instance_id))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"signals: /signals/<routine> now reaches {instance_id}")
    return 0


def _rotate_access_token(directory: Path) -> int:
    from kinby.hub import HubAccess, HubRegistry

    access = HubAccess(HubRegistry(directory), SecretRegistry())
    print("The previous access token and its sessions are now closed:")
    print(f"access token: {access.rotate()}")
    return 0


def _rotate_update_token(directory: Path) -> int:
    from kinby.hub import HubAccess, HubRegistry

    access = HubAccess(HubRegistry(directory), SecretRegistry())
    print("This token can only run instance updates. Any previous update token is now refused:")
    print(f"update token: {access.rotate_update_token()}")
    return 0


async def _thread_for_session(
    client: ContractClient,
    thread_id: UUID | None,
) -> UUID | ErrorEnvelope:
    if thread_id is None:
        created = await client.call(THREAD_CREATE, ThreadCreateCommand())
        if isinstance(created, ErrorEnvelope):
            return created
        return created.id
    listed = await client.call(THREAD_LIST, ThreadListCommand(filter=ThreadFilter.ALL, limit=None))
    if isinstance(listed, ErrorEnvelope):
        return listed
    if thread_id not in {thread.id for thread in listed.threads}:
        return ErrorEnvelope(
            code=ErrorCode.NOT_FOUND,
            message=f'Thread "{thread_id}" was not found.',
            retryable=False,
        )
    return thread_id


async def _create_thread(client: ContractClient, title: str | None) -> int:
    created = await client.call(THREAD_CREATE, ThreadCreateCommand(title=title))
    if isinstance(created, ErrorEnvelope):
        print(format_error(created), file=sys.stderr)
        return 1
    print(f"id: {created.id}")
    print(f"created at: {created.created_at.isoformat()}")
    return 0


async def _list_threads(
    client: ContractClient, thread_filter: ThreadFilter, routine: RoutineName | None
) -> int:
    listed = await client.call(
        THREAD_LIST, ThreadListCommand(filter=thread_filter, routine=routine, limit=None)
    )
    if isinstance(listed, ErrorEnvelope):
        print(format_error(listed), file=sys.stderr)
        return 1
    for thread in listed.threads:
        print(f"{thread.id}\t{thread.created_at.isoformat()}\t{thread.title or ''}")
    return 0


async def _archive_thread(client: ContractClient, thread_id: UUID) -> int:
    archived = await client.call(THREAD_ARCHIVE, ThreadArchiveCommand(thread_id=thread_id))
    if isinstance(archived, ErrorEnvelope):
        print(format_error(archived), file=sys.stderr)
        return 1
    print(f"archived {archived.id}")
    return 0


async def _unarchive_thread(client: ContractClient, thread_id: UUID) -> int:
    unarchived = await client.call(THREAD_UNARCHIVE, ThreadUnarchiveCommand(thread_id=thread_id))
    if isinstance(unarchived, ErrorEnvelope):
        print(format_error(unarchived), file=sys.stderr)
        return 1
    print(f"unarchived {unarchived.id}")
    return 0


async def _list_routines(instance: Instance) -> int:
    async with _instance_session(instance) as client:
        return await show_routines(client, sys.stdout, sys.stderr)


async def _run_routine(
    instance: Instance,
    name: RoutineName,
    payload_path: Path | None,
) -> int:
    try:
        payload = _read_routine_payload(payload_path) if payload_path is not None else None
    except (OSError, UnicodeDecodeError) as exc:
        print(f'Could not read payload "{payload_path}": {exc}', file=sys.stderr)
        return 1
    async with _instance_session(instance) as client:
        return await _run_routine_command(client, name, instance.path, payload)


async def _run_routine_command(
    client: ContractClient,
    name: RoutineName,
    instance_path: Path,
    payload: RoutinePayload | None,
) -> int:
    accepted = await client.call(ROUTINE_RUN, RoutineRunCommand(name=name, payload=payload))
    if isinstance(accepted, ErrorEnvelope):
        print(format_error(accepted), file=sys.stderr)
        return 1
    print(f"thread: {accepted.thread_id}")
    stream = await client.subscribe(
        THREAD_SUBSCRIBE, ThreadSubscribeCommand(thread_id=accepted.thread_id)
    )
    if isinstance(stream, ErrorEnvelope):
        print(format_error(stream), file=sys.stderr)
        return 1
    status = 0
    try:
        async for event in stream.items:
            if isinstance(event, ErrorEnvelope):
                print(format_error(event), file=sys.stderr)
                status = 1
                break
            if isinstance(event.payload, ApprovalRequested):
                print("Routine parked, waiting for approval.", file=sys.stderr)
                command = shlex.join(
                    (
                        "kinby",
                        "repl",
                        "--thread",
                        str(accepted.thread_id),
                        "--instance",
                        str(instance_path),
                    )
                )
                print(f"Resume with: {command}")
                status = 1
                break
            render_event(event, sys.stdout, sys.stderr)
            if isinstance(event.payload, TurnFailed):
                status = 1
            if is_turn_closing(event.payload):
                break
    finally:
        await stream.items.aclose()
    return status


def _reminder_call(
    args: argparse.Namespace,
) -> Callable[[ContractClient, TextIO, TextIO], Awaitable[int]]:
    """The reminder method *args* asks for. Raises ValidationError when they make no command."""
    match args.reminder_command:
        case "list":
            return partial(show_reminders, ReminderListCommand(closed=args.all))
        case "create":
            command = {"prompt": args.prompt, "title": args.title, "thread_id": args.thread}
            return partial(
                create_reminder, ReminderCreateCommand.model_validate(command | _times(args))
            )
        case "update":
            command = {"id": args.reminder_id, "prompt": args.prompt, "title": args.title}
            return partial(
                update_reminder, ReminderUpdateCommand.model_validate(command | _times(args))
            )
        case _:
            return partial(cancel_reminder, ReminderCancelCommand(id=args.reminder_id))


def _times(args: argparse.Namespace) -> dict[str, str | None]:
    return {"delay": args.delay, "at": args.at, "timezone": args.timezone}


async def _call_reminder(
    instance: Instance,
    call: Callable[[ContractClient, TextIO, TextIO], Awaitable[int]],
    clock: Callable[[], datetime],
) -> int:
    async with _instance_session(instance, clock=clock) as client:
        return await call(client, sys.stdout, sys.stderr)


def _read_routine_payload(path: Path) -> RoutinePayload:
    body = path.read_text(encoding="utf-8")
    try:
        json.loads(body)
    except json.JSONDecodeError:
        content_type = "text/plain"
    else:
        content_type = "application/json"
    return RoutinePayload(body=body, content_type=content_type)


def main(
    argv: list[str] | None = None,
    *,
    today: Callable[[], date] = utc_today,
    now: Callable[[], datetime] = utc_now,
) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    # `hub update`, `hub adopt` and the hub reads reach a hub over the network and take no hub
    # directory. argparse cannot let a subcommand stand where `hub` expects that directory, so
    # each parses alone.
    if arguments[:2] == ["hub", "update"]:
        return update_on_hub(arguments[2:])
    if arguments[:2] == ["hub", "adopt"]:
        return adopt_on_hub(arguments[2:])
    if arguments[:2] in (["hub", "read"], ["hub", "methods"], ["hub", "help"], ["hub", "wait"]):
        return read_on_hub(arguments[1:])
    parser = argparse.ArgumentParser(prog="kinby")
    parser.set_defaults(verbose=False)
    parser.add_argument(
        "--version",
        action="store_true",
        help="print the kinby version and exit",
    )
    subparsers = parser.add_subparsers(dest="command")
    init_parser = subparsers.add_parser(
        "init",
        help="create a readable starter instance",
    )
    init_parser.add_argument("directory", help="instance directory to create")
    init_parser.add_argument(
        "--model",
        default=PLACEHOLDER_MODEL,
        help="value for [models].main (a placeholder is used when omitted)",
    )
    hub_parser = subparsers.add_parser(
        "hub",
        help="run the instance management hub",
        epilog=(
            "kinby hub update --help: update one instance on a running hub, as CI does. "
            "kinby hub adopt --help: preview or adopt an existing instance. "
            "kinby hub methods: the reads the home instance makes with kinby hub read."
        ),
    )
    hub_parser.add_argument("directory", type=Path, help="hub state directory")
    hub_parser.add_argument(
        "--source",
        type=Path,
        default=Path.cwd(),
        help="kinby Git repository used to build images",
    )
    hub_parser.add_argument(
        "--docker-host-directory",
        type=Path,
        help="hub directory path as seen by the Docker host",
    )
    hub_parser.add_argument(
        "--network",
        default="kinby_private",
        help="private Docker network shared with the hub",
    )
    hub_parser.add_argument(
        "--listen",
        default="0.0.0.0:8080",
        help="host:port the hub's contract server listens on",
    )
    hub_parser.add_argument(
        "--private-url",
        default="http://hub:8080",
        help="where the hub's instances reach it on the private network",
    )
    hub_parser.add_argument(
        "--public-url",
        help="where the user reaches the hub, which notifications link into",
    )
    hub_parser.add_argument(
        "--browser-image",
        help="image to run the browser service from (default: no browser service)",
    )
    hub_parser.add_argument(
        "--browser-network",
        default="kinby_browser",
        help="Docker network the browser service shares with the hub alone",
    )
    hub_parser.add_argument(
        "--browser-cap",
        type=int,
        default=3,
        help="how many browsers the browser service runs at once",
    )
    for kind, containers in _LIMITED_CONTAINERS.items():
        variable = f"KINBY_HUB_{kind.upper()}"
        hub_parser.add_argument(
            f"--{kind}-memory",
            type=_memory_limit,
            default=os.environ.get(f"{variable}_MEMORY"),
            help=f"memory limit for {containers}, such as 2g (env {variable}_MEMORY)",
        )
        hub_parser.add_argument(
            f"--{kind}-pids",
            type=_pids_limit,
            default=os.environ.get(f"{variable}_PIDS"),
            help=f"process limit for {containers} (env {variable}_PIDS)",
        )
    hub_parser.add_argument(
        "--web-app",
        type=Path,
        help="directory holding the built web app (default: the one the hub image carries)",
    )
    hub_subparsers = hub_parser.add_subparsers(dest="hub_command")
    hub_token_parser = hub_subparsers.add_parser(
        "token",
        help="manage the hub access token",
    )
    hub_token_parser.add_subparsers(dest="token_command", required=True).add_parser(
        "rotate",
        help="replace the access token and end open sessions",
    )
    hub_update_token_parser = hub_subparsers.add_parser(
        "update-token",
        help="manage the token that can only run instance updates",
    )
    hub_update_token_parser.add_subparsers(dest="token_command", required=True).add_parser(
        "rotate",
        help="issue the update token, refusing any previous one",
    )
    hub_signals_parser = hub_subparsers.add_parser(
        "signals",
        help="point the public /signals path at one managed instance",
    )
    hub_signals_parser.add_argument(
        "instance_id",
        help="hub instance id that keeps the established webhook URL",
    )
    instance_parser = subparsers.add_parser(
        "instance",
        help="inspect an instance",
    )
    instance_subparsers = instance_parser.add_subparsers(dest="instance_command")
    show_parser = instance_subparsers.add_parser(
        "show",
        help="show the resolved instance settings",
    )
    _add_instance_selector(show_parser, "instance directory to inspect")
    repl_parser = subparsers.add_parser(
        "repl",
        help="open a REPL on an instance",
    )
    _add_instance_selector(repl_parser, "instance directory to open")
    repl_parser.add_argument(
        "--connect",
        help="contract server URL to drive instead of a local instance",
    )
    repl_parser.add_argument(
        "--model",
        help="override [models].main for this session",
    )
    repl_parser.add_argument(
        "--thread",
        help="resume this thread instead of creating one",
    )
    repl_parser.add_argument(
        "--verbose",
        action="store_true",
        help="show debug logs",
    )
    serve_parser = subparsers.add_parser(
        "serve",
        help="run scheduled routines without a REPL",
    )
    _add_instance_selector(serve_parser, "instance to serve")
    serve_parser.add_argument(
        "--verbose",
        action="store_true",
        help="show debug logs",
    )
    workbench_parser = subparsers.add_parser(
        "workbench",
        help="run a workbench's runtime, which the hub starts in the workbench's container",
    )
    workbench_parser.add_argument(
        "--listen",
        required=True,
        help="host:port the workbench's server listens on",
    )
    workbench_parser.add_argument(
        "--workspace-source",
        help="the git URL its workspace is cloned from at its first start",
    )
    thread_parser = subparsers.add_parser(
        "thread",
        help="create, list, show and archive threads",
    )
    thread_subparsers = thread_parser.add_subparsers(dest="thread_command")
    thread_create_parser = thread_subparsers.add_parser(
        "create",
        help="create a thread",
    )
    _add_instance_selector(thread_create_parser, "instance that owns the thread")
    thread_create_parser.add_argument("--title", help="optional thread title")
    thread_list_parser = thread_subparsers.add_parser(
        "list",
        help="list threads",
    )
    _add_instance_selector(thread_list_parser, "instance whose threads to list")
    thread_list_parser.add_argument(
        "--filter",
        type=ThreadFilter,
        choices=list(ThreadFilter),
        default=ThreadFilter.SIDEBAR,
        help="which threads to list: the sidebar's (the default), all, or the archived ones",
    )
    thread_list_parser.add_argument(
        "--routine",
        type=RoutineName,
        help="list only this routine's runs, within the filter",
    )
    thread_show_parser = thread_subparsers.add_parser(
        "show",
        help="print a thread's or a factory run's events as JSON, one per line",
    )
    thread_show_parser.add_argument("thread_id", type=UUID, help="thread or factory run to show")
    _add_instance_selector(thread_show_parser, "instance that owns the thread")
    thread_archive_parser = thread_subparsers.add_parser(
        "archive",
        help="archive a thread, which leaves the sidebar",
    )
    thread_archive_parser.add_argument("thread_id", type=UUID, help="thread to archive")
    _add_instance_selector(thread_archive_parser, "instance that owns the thread")
    thread_unarchive_parser = thread_subparsers.add_parser(
        "unarchive",
        help="mark an archived thread as no longer archived",
    )
    thread_unarchive_parser.add_argument("thread_id", type=UUID, help="thread to unarchive")
    _add_instance_selector(thread_unarchive_parser, "instance that owns the thread")
    routine_parser = subparsers.add_parser("routine", help="list and run routines")
    routine_subparsers = routine_parser.add_subparsers(dest="routine_command")
    routine_list = routine_subparsers.add_parser("list", help="show routine schedules and history")
    _add_instance_selector(routine_list, "instance whose routines to list")
    routine_run = routine_subparsers.add_parser("run", help="run a routine manually")
    routine_run.add_argument("name", help="routine name")
    routine_run.add_argument("--payload", type=Path, help="delivery payload file")
    _add_instance_selector(routine_run, "instance that owns the routine")
    reminder_parser = subparsers.add_parser(
        "reminder", help="list, create, update and cancel reminders"
    )
    reminder_subparsers = reminder_parser.add_subparsers(dest="reminder_command")
    reminder_list = reminder_subparsers.add_parser("list", help="show pending reminders")
    reminder_list.add_argument(
        "--all",
        "--include-closed",
        dest="all",
        action="store_true",
        help="include fired, cancelled and failed reminders",
    )
    _add_instance_selector(reminder_list, "instance whose reminders to list")
    reminder_create = reminder_subparsers.add_parser("create", help="schedule a reminder")
    reminder_create.add_argument("prompt", help="what the reminder's turn is told when it fires")
    reminder_create.add_argument("--title", help="title of the fresh thread it opens")
    reminder_create.add_argument(
        "--thread", type=UUID, help="thread to wake in (default: a fresh thread)"
    )
    reminder_update = reminder_subparsers.add_parser("update", help="change a pending reminder")
    reminder_update.add_argument("reminder_id", type=UUID, help="reminder to change")
    reminder_update.add_argument("--prompt", help="new prompt")
    reminder_update.add_argument("--title", help="new title")
    for parser_with_time, required in ((reminder_create, True), (reminder_update, False)):
        time = parser_with_time.add_mutually_exclusive_group(required=required)
        time.add_argument("--delay", help="how long from now it comes due, such as 30m or 1h30m")
        time.add_argument(
            "--at", help="ISO 8601 time it comes due, local to --timezone without an offset"
        )
        parser_with_time.add_argument(
            "--timezone", help="IANA time zone (default: the instance's routines time zone)"
        )
        _add_instance_selector(parser_with_time, "instance that owns the reminder")
    reminder_cancel = reminder_subparsers.add_parser("cancel", help="cancel a pending reminder")
    reminder_cancel.add_argument("reminder_id", type=UUID, help="reminder to cancel")
    _add_instance_selector(reminder_cancel, "instance that owns the reminder")
    memory_parser = subparsers.add_parser(
        "memory",
        help="search and open the instance's memory without changing it",
    )
    memory_parser.set_defaults(directory=None)
    memory_subparsers = memory_parser.add_subparsers(dest="memory_command")
    memory_search = memory_subparsers.add_parser(
        "search",
        help="print matching facts, and episodes under a date bound or when no fact matches",
    )
    memory_search.add_argument(
        "query", nargs="+", help="words a hit's description or subjects hold, any of them"
    )
    memory_search.add_argument(
        "--after",
        type=date.fromisoformat,
        help="include memories dated on or after this ISO 8601 date",
    )
    memory_search.add_argument(
        "--before",
        type=date.fromisoformat,
        help="include memories dated on or before this ISO 8601 date",
    )
    memory_search.add_argument("--instance", dest="instance_directory", help="instance to search")
    memory_open = memory_subparsers.add_parser("open", help="print one memory's body")
    memory_open.add_argument("node", help="node id from kinby memory search")
    memory_open.add_argument("--instance", dest="instance_directory", help="instance to read")
    usage_parser = subparsers.add_parser(
        "usage",
        help="show token usage and context size",
    )
    _add_instance_selector(usage_parser, "instance whose usage to show")
    usage_parser.add_argument(
        "--since",
        help="include events at or after this ISO 8601 time with a timezone",
    )
    usage_parser.add_argument(
        "--until",
        help="include events at or before this ISO 8601 time with a timezone",
    )
    stats_parser = subparsers.add_parser(
        "stats",
        help="show instance statistics",
    )
    _add_instance_selector(stats_parser, "instance whose statistics to show")
    stats_parser.add_argument(
        "--since",
        help="include turns closed at or after this ISO 8601 time with a timezone",
    )
    stats_parser.add_argument(
        "--until",
        help="include turns closed at or before this ISO 8601 time with a timezone",
    )
    stats_parser.add_argument(
        "--by",
        choices=[size.value for size in StatsBucketSize],
        default="day",
        help="group turns by UTC day or Monday-starting week",
    )
    args = parser.parse_args(arguments)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=_LOG_FORMAT,
        stream=_CurrentStderr(),
        force=True,
    )
    if args.version:
        print(f"kinby {version('kinby')}")
        return 0
    if args.command == "init":
        try:
            path = init_instance(Path(args.directory), model=args.model)
        except InstanceExistsError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"Created instance at {path}")
        return 0
    if args.command == "hub":
        try:
            if args.hub_command == "token":
                return _rotate_access_token(args.directory)
            if args.hub_command == "update-token":
                return _rotate_update_token(args.directory)
            if args.hub_command == "signals":
                return _set_signal_alias(args.directory, args.instance_id)
        except DatabaseUpgradeError as exc:
            print(exc, file=sys.stderr)
            return 1
        try:
            listen = parse_listen(args.listen)
        except ValueError as exc:
            print(f"--listen {exc}", file=sys.stderr)
            return 1
        host_directory = args.docker_host_directory or args.directory
        return asyncio.run(
            _run_hub(
                args.directory,
                args.source,
                host_directory,
                args.network,
                listen,
                args.web_app,
                args.private_url,
                args.public_url,
                args.browser_image,
                args.browser_network,
                args.browser_cap,
                _resource_limits(args),
            )
        )
    if args.command == "workbench":
        try:
            listen = parse_listen(args.listen)
        except ValueError as exc:
            print(f"--listen {exc}", file=sys.stderr)
            return 1
        token = os.environ.get(CONTROL_TOKEN_VARIABLE)
        if not token:
            print(
                f"{CONTROL_TOKEN_VARIABLE} is not set, so no hub could reach the workbench.",
                file=sys.stderr,
            )
            return 1
        directory = Path(os.environ.get("KINBY_INSTANCE", "/instance"))
        workspace = directory / WORKSPACE_DIR
        try:
            prepare_workspace(workspace, args.workspace_source)
        except subprocess.CalledProcessError:
            print(f"Could not clone {args.workspace_source} into {workspace}.", file=sys.stderr)
            return 1
        secrets = container_secrets(directory / STATE_DIR)
        _redact_logs(secrets)
        return asyncio.run(_serve_workbench(listen, ControlToken(token), directory, secrets))
    try:
        match args.command:
            case "instance" if args.instance_command == "show":
                instance = _load_selected_instance(args)
                _print_instance(instance)
                _print_turn_inputs(instance, today())
                return 0
            case "repl" if args.connect and (args.directory or args.instance_directory):
                print(
                    "--connect opens a REPL on a contract server, not on an instance directory",
                    file=sys.stderr,
                )
                return 1
            case "repl":
                try:
                    thread_id = UUID(args.thread) if args.thread else None
                except ValueError:
                    print(
                        "--thread must be a thread id from kinby thread list",
                        file=sys.stderr,
                    )
                    return 1
                if args.connect:
                    _redact_logs(environment_secrets())
                    return _repl_on_server(args.connect, thread_id)
                instance = _load_selected_instance(args, model_override=args.model)
                _redact_logs(container_secrets(instance.manifest.state_dir))
                _print_instance(instance)
                with runtime_lock(instance.manifest.state_dir):
                    return asyncio.run(
                        _run_instance(
                            instance,
                            model_override=args.model,
                            thread_id=thread_id,
                        )
                    )
            case "serve":
                instance = _load_selected_instance(args)
                _redact_logs(container_secrets(instance.manifest.state_dir))
                _print_instance(instance)
                with runtime_lock(instance.manifest.state_dir):
                    return asyncio.run(_serve_instance(instance))
            case "thread" if args.thread_command == "list":
                client = _contract_client(_load_selected_instance(args), now)
                return asyncio.run(_list_threads(client, args.filter, args.routine))
            case "thread" if args.thread_command == "show":
                state_dir = _load_selected_instance(args).manifest.state_dir
                return _show_thread(state_dir, args.thread_id)
            case "thread" if args.thread_command is not None:
                instance = _load_selected_instance(args)
                client = _contract_client(instance, now)
                with runtime_lock(instance.manifest.state_dir):
                    match args.thread_command:
                        case "create":
                            return asyncio.run(_create_thread(client, args.title))
                        case "archive":
                            return asyncio.run(_archive_thread(client, args.thread_id))
                        case "unarchive":
                            return asyncio.run(_unarchive_thread(client, args.thread_id))
            case "routine" if args.routine_command in {"list", "run"}:
                instance = _load_selected_instance(args)
                with runtime_lock(instance.manifest.state_dir):
                    if args.routine_command == "run":
                        return asyncio.run(
                            _run_routine(instance, RoutineName(args.name), args.payload)
                        )
                    return asyncio.run(_list_routines(instance))
            case "reminder" if args.reminder_command is not None:
                try:
                    call = _reminder_call(args)
                except ValidationError as exc:
                    for error in exc.errors():
                        print(error["msg"].removeprefix("Value error, "), file=sys.stderr)
                    return 1
                instance = _load_selected_instance(args)
                with runtime_lock(instance.manifest.state_dir):
                    return asyncio.run(_call_reminder(instance, call, now))
            case "memory" if args.memory_command is not None:
                attempt = session_attempt()
                if args.instance_directory is None and attempt and reads_owner_memory():
                    return asyncio.run(_owner_memory(args, attempt))
                instance = _load_selected_instance(args)
                memory = GraphStore(instance.path, instance.manifest.state_dir)
                match args.memory_command:
                    case "search":
                        query = " ".join(args.query)
                        hits = memory.recall(query, after=args.after, before=args.before)
                        print(hits_json(hits))
                    case "open":
                        node = NodeId(args.node)
                        print(open_memory(memory, node))
                        keep_recall(instance.manifest.state_dir, (node,))
                return 0
            case "usage":
                command = _range_command(lambda: _usage_command(args))
                if command is None:
                    return 1
                client = _contract_client(_load_selected_instance(args), now)
                return asyncio.run(_show_usage(client, command))
            case "stats":
                command = _range_command(lambda: _stats_command(args))
                if command is None:
                    return 1
                instance = _load_selected_instance(args)
                client = _contract_client(instance, now)
                return asyncio.run(_show_stats(client, command, instance.manifest.state_dir))
    except (
        DatabaseUpgradeError,
        InstanceNotFoundError,
        InstanceBusyError,
        InsecureContractUrl,
        ManifestError,
        NodeNotFound,
        InvalidNodeId,
        MemoryNodeError,
    ) as exc:
        # A container's log holds both streams, and the reason must land after what came before.
        sys.stdout.flush()
        print(exc, file=sys.stderr)
        return 1
    parser.print_help()
    return 0
