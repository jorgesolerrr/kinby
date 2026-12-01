"""Assemble the core model tools for one instance, and tell each tool's state."""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from kinby.contracts import BuiltInToolGroup, ToolState
from kinby.core.clock import utc_now
from kinby.instance import Instance, Tools, ToolStates
from kinby.memory import GraphStore, memory_tools
from kinby.plugins import defaults
from kinby.plugins.browser_tools import BROWSER_TOOLS, browser_tools
from kinby.plugins.coding_runs import coding_run_tools
from kinby.plugins.hub import hub_tools
from kinby.plugins.instance_tools import instance_tools
from kinby.plugins.intake import intake_tools
from kinby.plugins.lines import line_tools
from kinby.plugins.notify import notify_tools
from kinby.plugins.registry import ToolSnapshot
from kinby.plugins.reminders import reminder_tools
from kinby.plugins.skills import Skill, skill_tool
from kinby.plugins.tool_search import SearchableGroup
from kinby.plugins.tools import Tool
from kinby.plugins.views import view_tools

#: Where the memory tools and the reminder tools are defined. They are built per turn, so their
#: source tells them apart.
_MEMORY_SOURCE = Path(memory_tools.__code__.co_filename).resolve()
_REMINDERS_SOURCE = Path(reminder_tools.__code__.co_filename).resolve()
#: What the system prompt calls each built-in group, and says of it.
_DESCRIBED = {
    BuiltInToolGroup.DEFAULTS: ("default tools", "Files, the shell and the web."),
    BuiltInToolGroup.MEMORY: ("memory tools", "Search, read and change what you remember."),
    BuiltInToolGroup.BROWSER: ("browser tools", "Drive a web browser."),
    BuiltInToolGroup.AUTHORED: ("authored tools", "The tools written for this instance."),
    BuiltInToolGroup.REMINDERS: ("reminder tools", "Schedule one-shot wakes."),
}


def core_tools(
    instance: Instance,
    skills: Sequence[Skill],
    *,
    clock: Callable[[], datetime] = utc_now,
) -> tuple[Tool, ...]:
    """Build the complete core tool set for one model turn, which reads the time from *clock*."""
    return (
        skill_tool(skills),
        *memory_tools(
            GraphStore(instance.path, instance.manifest.state_dir), today=lambda: clock().date()
        ),
        *instance_tools(instance),
        *intake_tools(),
        *line_tools(),
        *notify_tools(),
        *view_tools(),
        *reminder_tools(clock),
        *hub_tools(),
        *browser_tools(instance),
        *coding_run_tools(instance),
    )


def built_in_states(tools: Tools) -> dict[BuiltInToolGroup, ToolStates]:
    """The states of each built-in group's tools, as the manifest's *tools* sets them."""
    return {group: tools.states(group) for group in BuiltInToolGroup}


def by_state(
    tools: ToolSnapshot, groups: Mapping[BuiltInToolGroup, ToolStates]
) -> tuple[ToolSnapshot, tuple[SearchableGroup, ...]]:
    """The loaded tools of *tools*, and the searchable ones by group, in the states of their
    built-in *groups*. A tool of no group is always loaded."""
    states = {tool.name: _state(tool, groups) for tool in tools.tools}
    searchable = [tool for tool in tools.tools if states[tool.name] is ToolState.SEARCHABLE]
    return (
        ToolSnapshot(tuple(tool for tool in tools.tools if states[tool.name] is ToolState.LOADED)),
        tuple(
            SearchableGroup(name, line, found)
            for group, (name, line) in _DESCRIBED.items()
            if (found := tuple(tool for tool in searchable if _group(tool) is group))
        ),
    )


def _state(tool: Tool, groups: Mapping[BuiltInToolGroup, ToolStates]) -> ToolState:
    group = _group(tool)
    if group is None or group not in groups:
        return ToolState.LOADED
    return groups[group].of(tool.name)


def _group(tool: Tool) -> BuiltInToolGroup | None:
    if tool.authored:
        return BuiltInToolGroup.AUTHORED
    if tool in defaults.TOOLS:
        return BuiltInToolGroup.DEFAULTS
    if tool in BROWSER_TOOLS:
        return BuiltInToolGroup.BROWSER
    if tool.source == _MEMORY_SOURCE:
        return BuiltInToolGroup.MEMORY
    if tool.source == _REMINDERS_SOURCE:
        return BuiltInToolGroup.REMINDERS
    return None
