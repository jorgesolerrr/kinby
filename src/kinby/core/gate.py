"""Decide whether one tool call may run."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from kinby.contracts import GateRule, PermissionMode, ToolCall
from kinby.core.protected_paths import is_protected
from kinby.core.shell_reads import is_shell_read
from kinby.instance.permissions import GateAction, GatePolicy
from kinby.plugins.tools import Tool


@dataclass(frozen=True)
class GateDecision:
    action: GateAction
    rule: GateRule


#: The rule of a call the gate treats as a write because an authored tool makes it.
AUTHORED_RULE = GateRule("authored.write")
#: The rule of a call its tool's check refused before the gate could ask for it.
INVALID_ARGUMENTS = GateRule("arguments.invalid")
#: The rule of a call its tool's preview refused before the gate could ask for it.
PREVIEW_REFUSED = GateRule("preview.refused")
#: The tools that open a URL. Each runs unasked for a URL already seen in the thread, and as a
#: write for any other (ADR 0110).
URL_READS = frozenset({"web_fetch", "browser_open"})

_PRESETS = {
    PermissionMode.READ_ONLY: {
        False: GateAction.ALLOW,
        True: GateAction.DENY,
    },
    PermissionMode.ASK: {
        False: GateAction.ALLOW,
        True: GateAction.ASK,
    },
    PermissionMode.AUTO: {
        False: GateAction.ALLOW,
        True: GateAction.ASK,
    },
    PermissionMode.FULL_ACCESS: {
        False: GateAction.ALLOW,
        True: GateAction.ALLOW,
    },
}


def evaluate(
    policy: GatePolicy,
    mode: PermissionMode,
    call: ToolCall,
    tool: Tool | None,
    workspace: Path,
    *,
    granted: bool = False,
    marked_read_only: bool = False,
    user_started: bool = False,
    same_page: bool = False,
    quoted: bool = False,
    seen_urls: Collection[str] = (),
    saved_outputs: Path | None = None,
) -> GateDecision:
    """Evaluate one call without running the tool or changing state.

    A hub tool's write asks in every mode but read-only, ahead of any rule (ADR 0096).
    Consolidation's own write runs unasked in every mode but read-only, where it is denied,
    also ahead of any rule (ADR 0100). So do notify and a write of a view's data, unless a rule
    names the tool (ADR 0103, ADR 0108), and a write of a view's page on a turn the user
    *user_started*, which on any other turn falls to the rules below as any write does
    (ADR 0131), and so does a reminder write (ADR 0136) and a remember, a standing one only
    when its quote is *quoted* from what the user wrote in the thread (ADR 0137). A page write
    that keeps the *same_page* the view holds is a write of its data.
    A routine grant, when *granted*, allows the call ahead of the mode in every mode but
    read-only, so the ceiling still bounds it (ADR 0112). An authored tool is a write whatever
    it declares, unless the user *marked_read_only* it (ADR 0109). A tool that opens a URL is
    allowed for one of the thread's *seen_urls*, and a write for any other (ADR 0110). A shell
    read runs unasked in ask and auto, once the bash patterns and a rule naming bash had their
    say (ADR 0119), and so does a read of the turn's *saved_outputs* (ADR 0121).
    """
    if tool is not None and tool.hub and tool.write:
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ASK
        return GateDecision(action, GateRule("hub.write"))
    if tool is not None and tool.consolidation:
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ALLOW
        return GateDecision(action, GateRule("consolidation.write"))
    if tool is not None and tool.notify and call.name not in policy.tools:
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ALLOW
        return GateDecision(action, GateRule("notify"))
    if (
        tool is not None
        and (tool.view or (tool.page and same_page))
        and call.name not in policy.tools
    ):
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ALLOW
        return GateDecision(action, GateRule("view"))
    if (
        tool is not None
        and (tool.page or tool.reminder)
        and user_started
        and call.name not in policy.tools
    ):
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ALLOW
        return GateDecision(action, GateRule("view.page" if tool.page else "reminder"))
    if (
        tool is not None
        and tool.remember
        and user_started
        and call.name not in policy.tools
        and (call.arguments.get("standing") is not True or quoted)
    ):
        action = GateAction.DENY if mode is PermissionMode.READ_ONLY else GateAction.ALLOW
        return GateDecision(action, GateRule("remember"))
    if (
        mode is not PermissionMode.READ_ONLY
        and call.name == "bash"
        and isinstance(command := call.arguments.get("command"), str)
    ):
        for index, pattern in enumerate(policy.bash.denylist):
            if re.search(pattern, command):
                return GateDecision(GateAction.DENY, GateRule(f"bash.deny[{index}]"))
        for index, pattern in enumerate(policy.bash.ask):
            if re.search(pattern, command):
                return GateDecision(GateAction.ASK, GateRule(f"bash.ask[{index}]"))
    override = policy.tools.get(call.name)
    if override is not None:
        return GateDecision(override, GateRule(f"tools.{call.name}"))
    if granted and mode is not PermissionMode.READ_ONLY:
        return GateDecision(GateAction.ALLOW, GateRule("routine.grant"))
    if (
        mode in (PermissionMode.ASK, PermissionMode.AUTO)
        and call.name == "bash"
        and tool is not None
        and not tool.authored
        and isinstance(command := call.arguments.get("command"), str)
        and is_shell_read(command, workspace, saved_outputs=saved_outputs)
    ):
        return GateDecision(GateAction.ALLOW, GateRule("bash.read"))
    if tool is not None and tool.authored and not marked_read_only:
        return GateDecision(_PRESETS[mode][True], AUTHORED_RULE)
    if call.name in URL_READS:
        url = call.arguments.get("url")
        if isinstance(url, str) and url in seen_urls:
            return GateDecision(GateAction.ALLOW, GateRule("web.seen_url"))
        return GateDecision(_PRESETS[mode][True], GateRule("web.unseen_url"))
    writes = tool is not None and tool.write and not tool.authored
    if (
        mode is PermissionMode.AUTO
        and writes
        and _paths_are_inside_workspace(tool, call, workspace)
    ):
        if _names_a_protected_path(tool, call, workspace):
            return GateDecision(GateAction.ASK, GateRule("mode.auto.protected_path"))
        return GateDecision(GateAction.ALLOW, GateRule("mode.auto.workspace"))
    return GateDecision(
        _PRESETS[mode][writes],
        GateRule(f"mode.{mode.value}.{'write' if writes else 'read'}"),
    )


def asks_every_call(
    policy: GatePolicy,
    mode: PermissionMode,
    tool: Tool,
    workspace: Path,
    *,
    granted: bool = False,
    marked_read_only: bool = False,
    user_started: bool = False,
) -> bool:
    """Whether the gate asks about every call to *tool* it does not deny, whatever the call's
    arguments: it asks about a call without any, and no other arguments could have it allow the
    call, as a seen URL, a shell read, a write inside the workspace in auto mode or a page write
    that keeps the page would."""
    call = ToolCall(call_id="", name=tool.name, arguments={}, write=tool.write)
    decision = evaluate(
        policy,
        mode,
        call,
        tool,
        workspace,
        granted=granted,
        marked_read_only=marked_read_only,
        user_started=user_started,
    )
    allowed_by_arguments = (
        decision.rule == "web.unseen_url"
        or (decision.rule.startswith("mode.") and (tool.name == "bash" or tool.page))
        or (decision.rule == "mode.auto.write" and bool(tool.paths))
    )
    return decision.action is GateAction.ASK and not allowed_by_arguments


def _paths_are_inside_workspace(tool: Tool, call: ToolCall, workspace: Path) -> bool:
    if not tool.paths:
        return False
    root = workspace.resolve()
    arguments = tool.resolve_paths(call.arguments, root)
    for parameter in tool.paths:
        path = arguments.get(parameter)
        if not isinstance(path, str) or not Path(path).is_relative_to(root):
            return False
    return True


def _names_a_protected_path(tool: Tool, call: ToolCall, workspace: Path) -> bool:
    return any(
        isinstance(path := call.arguments.get(parameter), str) and is_protected(path, workspace)
        for parameter in tool.paths
    )
