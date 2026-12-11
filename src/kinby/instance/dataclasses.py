"""Typed data loaded from an instance manifest."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from kinby.contracts import BuiltInToolGroup, FeedbackPolicy, RecapPolicy, SearchBackend, ToolState

MatchingRule = Literal[
    "explicit directory",
    "KINBY_INSTANCE",
    "walk-up",
    "home default",
]


@dataclass(frozen=True)
class Models:
    """Models selected for one instance."""

    main: str
    recap: str
    embed: str | None


@dataclass(frozen=True)
class ModelPrice:
    """Prices per million tokens for one model."""

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None


@dataclass(frozen=True)
class Conventions:
    """Workspace instruction files and skill directories that exist."""

    instructions: tuple[Path, ...]
    skills: tuple[Path, ...]


@dataclass(frozen=True)
class Workspace:
    """The workspace configured for one instance."""

    path: Path
    source: str | None
    conventions: Conventions
    snapshots: bool = True


@dataclass(frozen=True)
class Memory:
    """Memory behavior selected for one instance."""

    recap: RecapPolicy


@dataclass(frozen=True)
class Compaction:
    """When a thread compacts on its own."""

    #: The compaction trigger in tokens. None when automatic compaction is off.
    trigger: int | None


@dataclass(frozen=True)
class Feedback:
    """Turn-rating prompt behavior selected for one instance."""

    ask: FeedbackPolicy


@dataclass(frozen=True)
class ToolStates:
    """The states of one tool group's tools: its *default*, and the *tools* with a state of their
    own, by name, while the group is *on*. A group that is off has every tool off."""

    default: ToolState
    tools: Mapping[str, ToolState] = field(default_factory=dict)
    on: bool = True

    def of(self, tool: str) -> ToolState:
        return self.tools.get(tool, self.default) if self.on else ToolState.OFF


@dataclass(frozen=True)
class Tools:
    """How the manifest configures kinby's tools."""

    #: The default tools' switch, which kinby's default skills follow.
    defaults: bool = True
    #: The states of each built-in group's tools, by group. A group left out has every tool
    #: loaded.
    groups: Mapping[BuiltInToolGroup, ToolStates] = field(default_factory=dict)
    search: SearchBackend = SearchBackend.BRAVE
    bash_timeout_seconds: int = 120
    #: The variables named like secrets bash passes on: on a workbench, the ones the factory of
    #: the step requires. An instance's bash passes none.
    bash_secrets: tuple[str, ...] = ()

    def states(self, group: BuiltInToolGroup) -> ToolStates:
        return self.groups.get(group, ToolStates(ToolState.LOADED))

    def offers(self, name: str) -> bool:
        """Whether the manifest leaves the default tool *name* on."""
        return (
            self.defaults and self.states(BuiltInToolGroup.DEFAULTS).of(name) is not ToolState.OFF
        )

    @property
    def search_key(self) -> str | None:
        """The variable holding the search backend's key, while web search is on."""
        return self.search.key_variable if self.offers("web_search") else None


@dataclass(frozen=True)
class Budgets:
    """Limits configured for turns and instance spending."""

    steps: int | None = None
    #: A limit on the turn's token usage: input and output added over its model calls, which
    #: counts the context once per call. It does not limit the context size.
    tokens: int | None = None
    seconds: float | None = None
    usd_per_day: float | None = None


@dataclass(frozen=True)
class Routines:
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))


@dataclass(frozen=True)
class Serve:
    host: str
    port: int


@dataclass(frozen=True)
class Manifest:
    """Validated settings from ``kinby.toml``."""

    id: str
    persona_name: str | None
    state_dir: Path
    models: Models
    workspace: Workspace
    memory: Memory
    feedback: Feedback
    compaction: Compaction
    tools: Tools
    budgets: Budgets
    prices: Mapping[str, ModelPrice]
    #: Context windows in tokens, by the models the manifest prices.
    windows: Mapping[str, int]
    routines: Routines = field(default_factory=Routines)
    serve: Serve | None = None
    browser: bool = False


@dataclass(frozen=True)
class Instance:
    path: Path
    manifest: Manifest
    matching_rule: MatchingRule
    routine_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
    )
    #: Held while the agent or a client writes or deletes an instance skill.
    skill_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
    )
    #: Held while a client writes the prompts, permissions.toml, or kinby.toml.
    config_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
    )
