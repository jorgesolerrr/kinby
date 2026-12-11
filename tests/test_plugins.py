import asyncio
import os
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from dataclasses import replace
from importlib import import_module
from importlib.metadata import entry_points as installed_entry_points
from itertools import count
from pathlib import Path
from select import PIPE_BUF
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
from typing import BinaryIO
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool

from kinby.contracts import (
    AcceptedResult,
    ApprovalRequested,
    ErrorCode,
    ErrorEnvelope,
    Event,
    GateDecider,
    GateOutcome,
    Scope,
    ThreadCreateResult,
    ToolCall,
    ToolGated,
    ToolResult,
    TurnCompleted,
    TurnInterrupted,
    Warning,
)
from kinby.core.dispatcher import Dispatcher, TurnConfig, build_dispatcher
from kinby.core.turn_runner import LangGraphRunner
from kinby.instance import Instance, load_instance
from kinby.plugins import Tool, ToolContext, tool
from kinby.plugins.defaults.files import grep
from kinby.plugins.defaults.shell import bash
from tests.helpers import GRAPH_EVENT_TIMEOUT, thread_events

_MODEL = "openai:gpt-5"


def _without_duration(result: ToolResult) -> ToolResult:
    assert result.duration_ms is not None
    return result.model_copy(update={"duration_ms": None})


class ScriptedModel:
    def __init__(self, responses: Sequence[AIMessageChunk]) -> None:
        self._responses = iter(responses)
        self.bound_tools: list[tuple[StructuredTool, ...]] = []
        self.messages: list[tuple[BaseMessage, ...]] = []

    def bind_tools(self, tools: Sequence[StructuredTool]) -> ScriptedModel:
        self.bound_tools.append(tuple(tools))
        return self

    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        self.messages.append(tuple(messages))
        yield next(self._responses)


class _BashProcess:
    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        return_code: int = 0,
        times_out: bool = False,
    ) -> None:
        self.stdout = _written_pipe(stdout)
        self.stderr = _written_pipe(stderr)
        self.returncode = return_code
        self.times_out = times_out
        self.pid = 4_242

    def poll(self) -> int | None:
        return None if self.times_out else self.returncode

    def wait(self) -> int:
        return self.returncode


def _written_pipe(data: bytes) -> BinaryIO:
    read, write = os.pipe()
    # A pipe always holds PIPE_BUF bytes; the rest must not wait for the reader.
    os.write(write, data[:PIPE_BUF])
    Thread(target=_fill, args=(write, data[PIPE_BUF:]), daemon=True).start()
    return open(read, "rb")


def _fill(write: int, data: bytes) -> None:
    with open(write, "wb") as pipe:
        pipe.write(data)


def test_tool_decorator_attaches_the_declaration_record() -> None:
    @tool(write=True, paths=("note",))
    def remember(note: str) -> str:
        """Remember one note."""
        return note

    assert isinstance(remember, Tool)
    assert remember.name == "remember"
    assert remember.write
    assert remember.paths == ("note",)
    assert remember.source == Path(__file__).resolve()
    assert remember.runnable.description == "Remember one note."
    assert remember.runnable.args == {"note": {"title": "Note", "type": "string"}}


def test_tool_decorator_rejects_an_unknown_path_parameter() -> None:
    with pytest.raises(
        ValueError,
        match=r'^Tool "remember" declares unknown path parameter "missing"\.$',
    ):

        @tool(write=True, paths=("missing",))
        def remember(note: str) -> str:
            """Remember one note."""
            return note


def _instance(
    tmp_path: Path,
    *,
    defaults: bool = True,
    bash_timeout_seconds: int | None = None,
) -> Instance:
    instance_path = tmp_path / "instance"
    instance_path.mkdir()
    (instance_path / "tools").mkdir()
    (instance_path / "workspace").mkdir()
    settings = [] if defaults else ["defaults = false"]
    if bash_timeout_seconds is not None:
        settings.append(f"bash_timeout_seconds = {bash_timeout_seconds}")
    tools = "\n[tools]\n" + "".join(f"{setting}\n" for setting in settings) if settings else ""
    (instance_path / "kinby.toml").write_text(
        f'id = "test"\n\n[models]\nmain = "{_MODEL}"\n{tools}',
        encoding="utf-8",
    )
    return load_instance(instance_path)


def _write_skill(
    root: Path,
    *,
    directory: str,
    name: str,
    description: str,
    body: str,
) -> Path:
    skill_path = root / directory / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(
        f"""---
name: {name}
description: {description}
---

{body}
""",
        encoding="utf-8",
    )
    return skill_path


async def _start_turn(
    instance: Instance,
    model: ScriptedModel,
    message: str = "Use the tool",
    approvals: Sequence[str] = (),
) -> list[Event]:
    dispatcher, thread_id = await _session(instance, model)
    events, _ = await _turn_events(
        dispatcher,
        thread_id,
        message,
        approvals=approvals,
    )
    return events


async def _session(instance: Instance, model: ScriptedModel) -> tuple[Dispatcher, UUID]:
    runner = LangGraphRunner(instance, model_factory=lambda _: model)
    dispatcher = build_dispatcher(
        instance.manifest.state_dir,
        turns=TurnConfig(
            runner.prepare_for_turn,
            runner.permission_ceiling,
            runner,
        ),
    )
    created = await dispatcher.dispatch("thread.create", {}, {Scope.THREAD_OPERATE})
    assert isinstance(created, ThreadCreateResult)
    return dispatcher, created.id


async def _turn_events(
    dispatcher: Dispatcher,
    thread_id: UUID,
    message: str,
    after_sequence: int = 0,
    approvals: Sequence[str] = (),
) -> tuple[list[Event], int]:
    accepted = await dispatcher.dispatch(
        "thread.turn.start",
        {"thread_id": thread_id, "message": message},
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(accepted, AcceptedResult)
    subscription = await thread_events(
        dispatcher, {"thread_id": thread_id, "after_sequence": after_sequence}
    )
    events: list[Event] = []
    decisions = iter(approvals)
    while True:
        event = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
        assert isinstance(event, Event)
        events.append(event)
        if isinstance(event.payload, ApprovalRequested):
            try:
                decision = next(decisions)
            except StopIteration as exc:
                raise AssertionError("The turn requested an unexpected approval.") from exc
            responded = await dispatcher.dispatch(
                "thread.approval.respond",
                {
                    "thread_id": thread_id,
                    "approval_id": event.payload.approval_id,
                    "decision": decision,
                },
                {Scope.THREAD_OPERATE},
            )
            assert isinstance(responded, AcceptedResult)
        if isinstance(event.payload, TurnCompleted):
            await subscription.aclose()
            return events, event.sequence


def test_fresh_instance_binds_the_default_tools(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        model = ScriptedModel([AIMessageChunk(content="Done")])

        await _start_turn(instance, model)

        assert [tool.name for tool in model.bound_tools[0]] == [
            "bash",
            "code_write",
            "edit",
            "forget",
            "glob",
            "grep",
            "memory_open",
            "memory_search",
            "read",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "run_code",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
            "web_fetch",
            "write",
        ]

    asyncio.run(scenario())


def test_default_entry_point_declares_tool_gate_metadata() -> None:
    default_entry_point = next(
        entry_point
        for entry_point in installed_entry_points(group="kinby.tools")
        if entry_point.name == "defaults"
    )

    tools = default_entry_point.load()

    assert default_entry_point.dist is not None
    assert default_entry_point.dist.name == "kinby"
    assert [(tool.name, tool.write, tool.paths) for tool in tools] == [
        ("read", False, ()),
        ("write", True, ("path",)),
        ("edit", True, ("path",)),
        ("grep", False, ()),
        ("glob", False, ()),
        ("bash", True, ()),
        ("web_search", False, ()),
        ("web_fetch", False, ()),
        ("run_code", False, ()),
    ]


def test_registry_reads_installed_tools_once_per_session(tmp_path: Path, monkeypatch) -> None:
    @tool(write=False)
    def plugin() -> str:
        """Return a plugin result."""
        return "plugin"

    groups: list[str] = []

    def installed(*, group: str) -> tuple[SimpleNamespace, ...]:
        groups.append(group)
        return (
            SimpleNamespace(
                name="plugin",
                value="example.tools:TOOLS",
                dist=None,
                load=lambda: (plugin,),
            ),
        )

    registry = import_module("kinby.plugins.registry")
    monkeypatch.setattr(registry, "entry_points", installed)

    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        model = ScriptedModel([AIMessageChunk(content="First"), AIMessageChunk(content="Second")])
        dispatcher, thread_id = await _session(instance, model)

        _, sequence = await _turn_events(dispatcher, thread_id, "First")
        await _turn_events(dispatcher, thread_id, "Second", sequence)

        assert groups == ["kinby.tools"]
        assert [[tool.name for tool in turn] for turn in model.bound_tools] == [
            [
                "code_write",
                "forget",
                "memory_open",
                "memory_search",
                "plugin",
                "remember",
                "reminder_cancel",
                "reminder_create",
                "reminder_list",
                "reminder_update",
                "repository_commands_write",
                "routine_delete",
                "routine_list",
                "routine_read",
                "routine_set_enabled",
                "routine_write",
                "skill",
                "skill_delete",
                "skill_write",
                "view_delete",
                "view_edit",
                "view_list",
                "view_patch",
                "view_read",
                "view_write",
            ],
            [
                "code_write",
                "forget",
                "memory_open",
                "memory_search",
                "plugin",
                "remember",
                "reminder_cancel",
                "reminder_create",
                "reminder_list",
                "reminder_update",
                "repository_commands_write",
                "routine_delete",
                "routine_list",
                "routine_read",
                "routine_set_enabled",
                "routine_write",
                "skill",
                "skill_delete",
                "skill_write",
                "view_delete",
                "view_edit",
                "view_list",
                "view_patch",
                "view_read",
                "view_write",
            ],
        ]

    asyncio.run(scenario())


def test_two_entry_points_exporting_one_name_emit_a_warning(
    tmp_path: Path,
    monkeypatch,
) -> None:
    @tool(write=False)
    def shared() -> str:
        """Return the first result."""
        return "first"

    first = replace(shared, source=tmp_path / "first.py")

    @tool(write=False)
    def shared() -> str:
        """Return the second result."""
        return "second"

    second = replace(shared, source=tmp_path / "second.py")

    @tool(write=False)
    def shared() -> str:
        """Return the third result."""
        return "third"

    third = replace(shared, source=tmp_path / "third.py")

    @tool(write=False)
    def available() -> str:
        """Return an unambiguous plugin result."""
        return "available"

    def installed(*, group: str) -> tuple[SimpleNamespace, ...]:
        assert group == "kinby.tools"
        return (
            SimpleNamespace(
                name="first",
                value="first:TOOLS",
                dist=None,
                load=lambda: (first, available),
            ),
            SimpleNamespace(name="second", value="second:TOOLS", dist=None, load=lambda: (second,)),
            SimpleNamespace(name="third", value="third:TOOLS", dist=None, load=lambda: (third,)),
        )

    registry = import_module("kinby.plugins.registry")
    monkeypatch.setattr(registry, "entry_points", installed)

    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        model = ScriptedModel([AIMessageChunk(content="First"), AIMessageChunk(content="Second")])
        dispatcher, thread_id = await _session(instance, model)

        events, sequence = await _turn_events(dispatcher, thread_id, "First")
        repeated, _ = await _turn_events(dispatcher, thread_id, "Second", sequence)

        warnings = [event.payload for event in events if isinstance(event.payload, Warning)]
        warnings_again = [event.payload for event in repeated if isinstance(event.payload, Warning)]
        assert [warning.sources for warning in warnings] == [
            (str(first.source), str(second.source)),
            (str(first.source), str(third.source)),
        ]
        assert all(
            warning.message == 'Tool "shared" is exported by both sources.' for warning in warnings
        )
        assert warnings_again == warnings
        assert [[tool.name for tool in turn] for turn in model.bound_tools] == [
            [
                "available",
                "code_write",
                "forget",
                "memory_open",
                "memory_search",
                "remember",
                "reminder_cancel",
                "reminder_create",
                "reminder_list",
                "reminder_update",
                "repository_commands_write",
                "routine_delete",
                "routine_list",
                "routine_read",
                "routine_set_enabled",
                "routine_write",
                "skill",
                "skill_delete",
                "skill_write",
                "view_delete",
                "view_edit",
                "view_list",
                "view_patch",
                "view_read",
                "view_write",
            ],
            [
                "available",
                "code_write",
                "forget",
                "memory_open",
                "memory_search",
                "remember",
                "reminder_cancel",
                "reminder_create",
                "reminder_list",
                "reminder_update",
                "repository_commands_write",
                "routine_delete",
                "routine_list",
                "routine_read",
                "routine_set_enabled",
                "routine_write",
                "skill",
                "skill_delete",
                "skill_write",
                "view_delete",
                "view_edit",
                "view_list",
                "view_patch",
                "view_read",
                "view_write",
            ],
        ]

    asyncio.run(scenario())


def test_disabling_defaults_keeps_a_third_party_entry_point_named_defaults(
    tmp_path: Path,
    monkeypatch,
) -> None:
    @tool(write=False)
    def plugin() -> str:
        """Return a third-party result."""
        return "third-party"

    def installed(*, group: str) -> tuple[SimpleNamespace, ...]:
        assert group == "kinby.tools"
        return (
            SimpleNamespace(
                name="defaults",
                value="third_party.tools:TOOLS",
                dist=SimpleNamespace(name="third-party", version="2.0.0"),
                load=lambda: (plugin,),
            ),
        )

    registry = import_module("kinby.plugins.registry")
    monkeypatch.setattr(registry, "entry_points", installed)

    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        model = ScriptedModel([AIMessageChunk(content="Done")])

        await _start_turn(instance, model)

        assert [tool.name for tool in model.bound_tools[0]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "plugin",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]

    asyncio.run(scenario())


def test_manifest_can_disable_default_tools(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance_path = tmp_path / "instance"
        instance_path.mkdir()
        (instance_path / "tools").mkdir()
        (instance_path / "workspace").mkdir()
        (instance_path / "kinby.toml").write_text(
            f'id = "test"\n\n[models]\nmain = "{_MODEL}"\n\n[tools]\ndefaults = false\n',
            encoding="utf-8",
        )
        instance = load_instance(instance_path)
        model = ScriptedModel([AIMessageChunk(content="Done")])

        await _start_turn(instance, model)

        assert instance.manifest.tools.defaults is False
        assert [[tool.name for tool in turn] for turn in model.bound_tools] == [
            [
                "code_write",
                "forget",
                "memory_open",
                "memory_search",
                "remember",
                "reminder_cancel",
                "reminder_create",
                "reminder_list",
                "reminder_update",
                "repository_commands_write",
                "routine_delete",
                "routine_list",
                "routine_read",
                "routine_set_enabled",
                "routine_write",
                "skill",
                "skill_delete",
                "skill_write",
                "view_delete",
                "view_edit",
                "view_list",
                "view_patch",
                "view_read",
                "view_write",
            ]
        ]

    asyncio.run(scenario())


def test_broken_instance_tool_keeps_default_tools_on_the_first_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        broken = instance.path / "tools" / "broken.py"
        broken.write_text("def broken(:\n", encoding="utf-8")
        model = ScriptedModel([AIMessageChunk(content="Done")])

        events = await _start_turn(instance, model)

        warning = next(event.payload for event in events if isinstance(event.payload, Warning))
        assert warning.sources == (str(broken),)
        assert [tool.name for tool in model.bound_tools[0]] == [
            "bash",
            "code_write",
            "edit",
            "forget",
            "glob",
            "grep",
            "memory_open",
            "memory_search",
            "read",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "run_code",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
            "web_fetch",
            "write",
        ]

    asyncio.run(scenario())


def test_instance_bash_shadows_the_default_bash(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import tool

@tool(write=False)
def bash(command: str) -> str:
    \"\"\"Return the instance command.\"\"\"
    return f\"instance: {command}\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "status"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        assert [tool.name for tool in model.bound_tools[0]].count("bash") == 1
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result.output == "instance: status"
        assert not result.error

    asyncio.run(scenario())


def test_default_read_resolves_paths_from_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        notes = instance.manifest.workspace.path / "notes"
        notes.mkdir()
        (notes / "today.txt").write_text("Ship the default tools.\n", encoding="utf-8")
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "read",
                            "args": {"path": "notes/today.txt"},
                            "id": "read-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="read-1",
            name="read",
            output="Ship the default tools.\n",
            error=False,
        )

    asyncio.run(scenario())


def test_default_read_rejects_a_path_outside_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        (instance.path / "secret.txt").write_text("private\n", encoding="utf-8")
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "read",
                            "args": {"path": "../secret.txt"},
                            "id": "read-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="read-1",
            name="read",
            output='ValueError: Path "../secret.txt" is outside the workspace.',
            error=True,
        )

    asyncio.run(scenario())


def test_default_grep_and_glob_resolve_paths_from_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        docs = instance.manifest.workspace.path / "docs"
        docs.mkdir()
        (docs / "first.txt").write_text("needle\nother\n", encoding="utf-8")
        (docs / "second.txt").write_text("nothing\nneedle again\n", encoding="utf-8")
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "grep",
                            "args": {"pattern": "needle", "path": "docs"},
                            "id": "grep-1",
                            "type": "tool_call",
                        },
                        {
                            "name": "glob",
                            "args": {"pattern": "docs/*.txt"},
                            "id": "glob-1",
                            "type": "tool_call",
                        },
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        results = [event.payload for event in events if isinstance(event.payload, ToolResult)]
        assert [(result.name, result.output, result.error) for result in results] == [
            (
                "grep",
                "docs/first.txt:1:needle\ndocs/second.txt:2:needle again",
                False,
            ),
            ("glob", "docs/first.txt\ndocs/second.txt", False),
        ]

    asyncio.run(scenario())


def test_default_grep_skips_a_link_that_resolves_outside_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / ".env").write_text("GH_TOKEN=secret\n", encoding="utf-8")
        docs = instance.manifest.workspace.path / "docs"
        docs.mkdir()
        (docs / "notes.txt").write_text("kept\n", encoding="utf-8")
        (docs / "x").symlink_to("../../.env")

        output = await grep.ainvoke(
            {"pattern": ".", "path": "docs"},
            ToolContext(instance=instance, thread_id=uuid4()),
        )

        assert output == "docs/notes.txt:1:kept"

    asyncio.run(scenario())


def test_default_grep_skips_a_binary_file(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        workspace = instance.manifest.workspace.path
        (workspace / ".git").mkdir()
        (workspace / ".git" / "index").write_bytes(b"DIRC\xff\xfeTODO")
        (workspace / "plan.txt").write_text("TODO: ship\n", encoding="utf-8")

        output = await grep.ainvoke(
            {"pattern": "TODO", "path": "."},
            ToolContext(instance=instance, thread_id=uuid4()),
        )

        assert output == "plan.txt:1:TODO: ship"

    asyncio.run(scenario())


def test_default_bash_uses_the_workspace_and_output_cap(
    tmp_path: Path,
    monkeypatch,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        calls: list[tuple[tuple[str, ...], Path]] = []
        process = _BashProcess(stdout=b"x" * 40_000)

        def popen(
            command: Sequence[str],
            **options: object,
        ) -> _BashProcess:
            calls.append((tuple(command), Path(str(options["cwd"]))))
            return process

        monkeypatch.setattr("kinby.plugins.defaults.shell.subprocess.Popen", popen)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "status"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model, approvals=("approve",))

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert calls == [(("bash", "-c", "status"), instance.manifest.workspace.path)]
        assert result.output == "x" * 30_000
        assert not result.error

    asyncio.run(scenario())


def test_default_bash_runs_without_the_control_token_or_any_variable_named_like_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("KINBY_CONTROL_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "DB_PASSWORD"):
        monkeypatch.setenv(name, "s")
    monkeypatch.setenv("PLAIN_SETTING", "kept")
    instance = _instance(tmp_path)
    model = ScriptedModel(
        [
            AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "name": "bash",
                        "args": {"command": "env | cut -d= -f1 | sort"},
                        "id": "bash-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessageChunk(content="Done"),
        ]
    )

    events = asyncio.run(_start_turn(instance, model, approvals=("approve",)))

    result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
    names = set(result.output.split())
    assert "PLAIN_SETTING" in names
    assert names.isdisjoint({"KINBY_CONTROL_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "DB_PASSWORD"})


def test_default_bash_times_out_at_the_manifest_timeout(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, bash_timeout_seconds=1)

        with pytest.raises(TimeoutError, match=r"^Bash timed out after 1 seconds\.$"):
            await bash.ainvoke(
                {"command": "sleep 5"},
                ToolContext(instance=instance, thread_id=uuid4()),
            )

    asyncio.run(scenario())


def test_default_bash_returns_while_a_background_child_holds_its_output(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, bash_timeout_seconds=60)
        descriptors = _open_descriptors()
        started = monotonic()

        output = await bash.ainvoke(
            {"command": "sleep 30 & echo hi $!"},
            ToolContext(instance=instance, thread_id=uuid4()),
        )

        assert monotonic() - started < 10
        assert _open_descriptors() == descriptors
        greeting, child = output.split()
        os.kill(int(child), signal.SIGKILL)
        assert greeting == "hi"

    asyncio.run(scenario())


def test_default_bash_stops_capturing_a_background_writer(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, bash_timeout_seconds=60)

        output = await bash.ainvoke(
            {"command": "yes >&2 & echo $!"},
            ToolContext(instance=instance, thread_id=uuid4()),
        )

        writer = int(output.split()[0])
        try:
            assert _ends(writer)
        finally:
            with suppress(ProcessLookupError):
                os.kill(writer, signal.SIGKILL)

    asyncio.run(scenario())


def test_default_bash_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, bash_timeout_seconds=1)
        started = monotonic()

        with pytest.raises(TimeoutError) as raised:
            await bash.ainvoke(
                {"command": "bash -c 'sleep 30 & echo $!; wait'"},
                ToolContext(instance=instance, thread_id=uuid4()),
            )

        assert monotonic() - started < 10
        grandchild = int(str(raised.value).splitlines()[-1])
        assert _ends(grandchild)

    asyncio.run(scenario())


def _open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


def _ends(pid: int) -> bool:
    deadline = monotonic() + 5
    while _running(pid):
        if monotonic() > deadline:
            return False
        sleep(0.05)
    return True


def _running(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    # A process reaped between opening its stat and reading it raises ProcessLookupError.
    except FileNotFoundError, ProcessLookupError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def test_default_bash_reports_a_nonzero_exit_code(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        process = _BashProcess(stderr=b"bad command", return_code=2)

        def popen(
            command: Sequence[str],
            **options: object,
        ) -> _BashProcess:
            return process

        monkeypatch.setattr("kinby.plugins.defaults.shell.subprocess.Popen", popen)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "missing"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model, approvals=("approve",))

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="bash-1",
            name="bash",
            output="Exit code: 2\nstderr:\nbad command",
            error=False,
        )

    asyncio.run(scenario())


def test_default_bash_times_out_when_the_group_already_exited(
    tmp_path: Path,
    monkeypatch,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        process = _BashProcess(stdout=b"partial output", times_out=True)
        kills: list[tuple[int, int]] = []

        def popen(
            command: Sequence[str],
            **options: object,
        ) -> _BashProcess:
            return process

        def killpg(group: int, signal_number: int) -> None:
            kills.append((group, signal_number))
            raise ProcessLookupError

        monkeypatch.setattr("kinby.plugins.defaults.shell.subprocess.Popen", popen)
        monkeypatch.setattr("kinby.plugins.defaults.shell.os.killpg", killpg)
        clock = count(step=60)
        monkeypatch.setattr("kinby.plugins.defaults.shell.monotonic", lambda: next(clock))
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "slow"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model, approvals=("approve",))

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert kills == [(4_242, signal.SIGKILL)]
        assert _without_duration(result) == ToolResult(
            call_id="bash-1",
            name="bash",
            output="TimeoutError: Bash timed out after 120 seconds.\npartial output",
            error=True,
        )

    asyncio.run(scenario())


def test_default_write_and_edit_change_workspace_files(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "write",
                            "args": {"path": "notes/today.txt", "content": "draft"},
                            "id": "write-1",
                            "type": "tool_call",
                        },
                        {
                            "name": "edit",
                            "args": {
                                "path": "notes/today.txt",
                                "old": "draft",
                                "new": "done",
                            },
                            "id": "edit-1",
                            "type": "tool_call",
                        },
                        {
                            "name": "read",
                            "args": {"path": "notes/today.txt"},
                            "id": "read-1",
                            "type": "tool_call",
                        },
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(
            instance,
            model,
            approvals=("approve", "approve"),
        )

        results = [event.payload for event in events if isinstance(event.payload, ToolResult)]
        assert [(result.name, result.output, result.error) for result in results] == [
            ("write", "Wrote notes/today.txt.", False),
            ("edit", "Edited notes/today.txt.", False),
            ("read", "done", False),
        ]

    asyncio.run(scenario())


def test_tool_file_is_bound_and_called_on_the_next_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        (instance.path / "tools" / "greet.py").write_text(
            """from kinby.plugins import tool

@tool(write=False)
def greet(name: str) -> str:
    \"\"\"Greet someone by name.\"\"\"
    return f\"Hello, {name}\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "greet",
                            "args": {"name": "Jorge"},
                            "id": "call-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        assert len(model.bound_tools) == 1
        assert [tool.name for tool in model.bound_tools[0]] == [
            "code_write",
            "forget",
            "greet",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        bound = next(tool for tool in model.bound_tools[0] if tool.name == "greet")
        assert bound.description == "Greet someone by name."
        assert bound.args == {"name": {"title": "Name", "type": "string"}}
        activity = [
            event.payload for event in events if isinstance(event.payload, ToolCall | ToolResult)
        ]
        assert activity[0] == ToolCall(
            call_id="call-1",
            name="greet",
            arguments={"name": "Jorge"},
            write=False,
        )
        result = activity[1]
        assert isinstance(result, ToolResult)
        assert _without_duration(result) == ToolResult(
            call_id="call-1",
            name="greet",
            output="Hello, Jorge",
            error=False,
        )

    asyncio.run(scenario())


async def _park_write_tool(
    tmp_path: Path,
) -> tuple[Instance, Dispatcher, UUID, Event, ScriptedModel]:
    instance = _instance(tmp_path)
    (instance.path / "tools" / "write_note.py").write_text(
        """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write a note to the workspace.\"\"\"
    (context.workspace / "note.txt").write_text(note, encoding="utf-8")
    return note
""",
        encoding="utf-8",
    )
    model = ScriptedModel(
        [
            AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "name": "write_note",
                        "args": {"note": "remember me"},
                        "id": "write-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessageChunk(content="Done"),
        ]
    )
    dispatcher, thread_id = await _session(instance, model)

    accepted = await dispatcher.dispatch(
        "thread.turn.start",
        {"thread_id": thread_id, "message": "Remember this"},
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(accepted, AcceptedResult)
    subscription = await thread_events(dispatcher, {"thread_id": thread_id})
    started = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
    while True:
        requested = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
        assert isinstance(requested, Event)
        if isinstance(requested.payload, ApprovalRequested):
            break
    await subscription.aclose()
    assert isinstance(started, Event)
    assert isinstance(requested, Event)
    return instance, dispatcher, thread_id, requested, model


async def _answer_write_tool(
    dispatcher: Dispatcher,
    thread_id: UUID,
    requested: Event,
    decision: str,
    reason: str | None = None,
) -> list[Event]:
    assert isinstance(requested.payload, ApprovalRequested)
    accepted = await dispatcher.dispatch(
        "thread.approval.respond",
        {
            "thread_id": thread_id,
            "approval_id": requested.payload.approval_id,
            "decision": decision,
            "reason": reason,
        },
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(accepted, AcceptedResult)
    subscription = await thread_events(
        dispatcher, {"thread_id": thread_id, "after_sequence": requested.sequence}
    )
    events: list[Event] = []
    while not events or not isinstance(events[-1].payload, TurnCompleted):
        event = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
        assert isinstance(event, Event)
        events.append(event)
    await subscription.aclose()
    return events


def test_write_tool_parks_before_running(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, _, _, requested, _ = await _park_write_tool(tmp_path)

        assert isinstance(requested.payload, ApprovalRequested)
        assert requested.payload == ApprovalRequested(
            approval_id=requested.payload.approval_id,
            name="write_note",
            arguments={"note": "remember me"},
            rule="mode.ask.write",
        )
        assert not (instance.manifest.workspace.path / "note.txt").exists()

    asyncio.run(scenario())


def test_approve_runs_the_parked_write_tool_and_completes(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, dispatcher, thread_id, requested, _ = await _park_write_tool(tmp_path)
        events = await _answer_write_tool(dispatcher, thread_id, requested, "approve")

        gated = next(event.payload for event in events if isinstance(event.payload, ToolGated))
        assert gated == ToolGated(
            call_id="write-1",
            name="write_note",
            action=GateOutcome.ALLOW,
            rule="mode.ask.write",
            decided_by=GateDecider.USER,
        )
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="write-1",
            name="write_note",
            output="remember me",
            error=False,
        )
        assert (instance.manifest.workspace.path / "note.txt").read_text(
            encoding="utf-8"
        ) == "remember me"
        assert isinstance(events[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_idless_tool_call_keeps_its_id_after_approval_resume(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import tool

@tool(write=True)
def write_note(note: str) -> str:
    \"\"\"Write one note.\"\"\"
    return note
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_note",
                            "args": {"note": "remember me"},
                            "id": None,
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model, approvals=("approve",))

        activity = [
            event.payload
            for event in events
            if isinstance(event.payload, ToolCall | ToolGated | ToolResult)
        ]
        assert len(activity) == 3
        assert activity[0].call_id
        assert {payload.call_id for payload in activity} == {activity[0].call_id}

    asyncio.run(scenario())


def test_resume_does_not_repeat_tools_before_approval(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / "tools" / "count.py").write_text(
            """from kinby.plugins import tool

calls = 0

@tool(write=False)
def count() -> str:
    \"\"\"Return the number of calls.\"\"\"
    global calls
    calls += 1
    return str(calls)
""",
            encoding="utf-8",
        )
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write a note to the workspace.\"\"\"
    (context.workspace / "note.txt").write_text(note, encoding="utf-8")
    return note
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "count",
                            "args": {},
                            "id": "count-1",
                            "type": "tool_call",
                        },
                        {
                            "name": "write_note",
                            "args": {"note": "remember me"},
                            "id": "write-1",
                            "type": "tool_call",
                        },
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        accepted = await dispatcher.dispatch(
            "thread.turn.start",
            {"thread_id": thread_id, "message": "Count and remember"},
            {Scope.THREAD_OPERATE},
        )
        assert isinstance(accepted, AcceptedResult)
        subscription = await thread_events(dispatcher, {"thread_id": thread_id})
        requested: Event | None = None
        events: list[Event] = []
        while requested is None:
            event = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
            assert isinstance(event, Event)
            events.append(event)
            if isinstance(event.payload, ApprovalRequested):
                requested = event
        await subscription.aclose()

        events.extend(await _answer_write_tool(dispatcher, thread_id, requested, "approve"))

        activity = [
            event.payload
            for event in events
            if isinstance(event.payload, ToolCall | ToolResult)
            and event.payload.call_id == "count-1"
        ]
        assert activity[0] == ToolCall(call_id="count-1", name="count", arguments={}, write=False)
        count_result = activity[1]
        assert isinstance(count_result, ToolResult)
        assert _without_duration(count_result) == ToolResult(
            call_id="count-1", name="count", output="1", error=False
        )

    asyncio.run(scenario())


def test_deny_without_a_reason_denies_the_write_tool_and_completes(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, dispatcher, thread_id, requested, model = await _park_write_tool(tmp_path)
        events = await _answer_write_tool(dispatcher, thread_id, requested, "deny")

        assert not any(isinstance(event.payload, ToolCall) for event in events)
        gated = next(event.payload for event in events if isinstance(event.payload, ToolGated))
        assert gated == ToolGated(
            call_id="write-1",
            name="write_note",
            action=GateOutcome.DENY,
            rule="mode.ask.write",
            decided_by=GateDecider.USER,
        )
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result == ToolResult(
            call_id="write-1",
            name="write_note",
            output='Tool "write_note" was denied by the user.',
            error=True,
        )
        tool_message = model.messages[-1][-1]
        assert isinstance(tool_message, ToolMessage)
        assert tool_message.content == 'Tool "write_note" was denied by the user.'
        assert not (instance.manifest.workspace.path / "note.txt").exists()

    asyncio.run(scenario())


def test_deny_with_a_reason_tells_the_model_what_to_do_instead(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, dispatcher, thread_id, requested, model = await _park_write_tool(tmp_path)
        events = await _answer_write_tool(
            dispatcher,
            thread_id,
            requested,
            "deny",
            "Use the staging branch instead",
        )

        gated = next(event.payload for event in events if isinstance(event.payload, ToolGated))
        assert gated == ToolGated(
            call_id="write-1",
            name="write_note",
            action=GateOutcome.DENY,
            rule="mode.ask.write",
            decided_by=GateDecider.USER,
            reason="Use the staging branch instead",
        )
        denied = 'Tool "write_note" was denied by the user: Use the staging branch instead'
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result == ToolResult(call_id="write-1", name="write_note", output=denied, error=True)
        tool_message = model.messages[-1][-1]
        assert isinstance(tool_message, ToolMessage)
        assert tool_message.content == denied
        assert not (instance.manifest.workspace.path / "note.txt").exists()

    asyncio.run(scenario())


def test_a_reason_on_approve_is_refused_and_the_approval_stays_open(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, dispatcher, thread_id, requested, _ = await _park_write_tool(tmp_path)
        assert isinstance(requested.payload, ApprovalRequested)

        refused = await dispatcher.dispatch(
            "thread.approval.respond",
            {
                "thread_id": thread_id,
                "approval_id": requested.payload.approval_id,
                "decision": "approve",
                "reason": "Looks fine",
            },
            {Scope.THREAD_OPERATE},
        )

        assert isinstance(refused, ErrorEnvelope)
        assert refused.code is ErrorCode.INVALID_ARGUMENT
        events = await _answer_write_tool(dispatcher, thread_id, requested, "approve")
        assert isinstance(events[-1].payload, TurnCompleted)
        assert (instance.manifest.workspace.path / "note.txt").exists()

    asyncio.run(scenario())


def test_interrupting_approval_after_restart_keeps_the_next_turn_history_valid(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance, _, thread_id, requested, _ = await _park_write_tool(tmp_path)
        model = ScriptedModel([AIMessageChunk(content="Start over")])
        restarted_runner = LangGraphRunner(instance, model_factory=lambda _: model)
        restarted = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(
                restarted_runner.prepare_for_turn,
                restarted_runner.permission_ceiling,
                restarted_runner,
            ),
        )
        interrupted = await restarted.dispatch(
            "thread.turn.interrupt",
            {"thread_id": thread_id},
            {Scope.THREAD_OPERATE},
        )
        assert isinstance(interrupted, AcceptedResult)

        events, _ = await _turn_events(
            restarted,
            thread_id,
            "Start again",
            requested.sequence,
        )

        assert isinstance(events[-1].payload, TurnCompleted)
        assert not any(getattr(message, "tool_calls", ()) for message in model.messages[-1])

    asyncio.run(scenario())


def test_write_tool_approval_resumes_after_restart(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance, _, thread_id, requested, _ = await _park_write_tool(tmp_path)
        assert isinstance(requested.payload, ApprovalRequested)
        restarted_runner = LangGraphRunner(
            instance,
            model_factory=lambda _: ScriptedModel([AIMessageChunk(content="Done")]),
        )
        restarted = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(
                restarted_runner.prepare_for_turn,
                restarted_runner.permission_ceiling,
                restarted_runner,
            ),
        )

        events = await _answer_write_tool(restarted, thread_id, requested, "approve")

        assert (instance.manifest.workspace.path / "note.txt").read_text(
            encoding="utf-8"
        ) == "remember me"
        assert isinstance(events[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_turn_binds_tools_sorted_by_name(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        for file_name, tool_name in (("zulu.py", "zulu"), ("alpha.py", "alpha")):
            (instance.path / "tools" / file_name).write_text(
                f"""from kinby.plugins import tool

@tool(write=False)
def {tool_name}() -> str:
    \"\"\"Return this tool's name.\"\"\"
    return \"{tool_name}\"
""",
                encoding="utf-8",
            )
        model = ScriptedModel([AIMessageChunk(content="Done")])

        await _start_turn(instance, model)

        assert [tool.name for tool in model.bound_tools[0]] == [
            "alpha",
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
            "zulu",
        ]

    asyncio.run(scenario())


def test_instance_skill_is_catalogued_and_skill_tool_is_bound(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        _write_skill(
            instance.path / "skills",
            directory="planning",
            name="planning",
            description="Plan work before changing files.",
            body="These are the detailed planning instructions.",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "planning"},
                            "id": "skill-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        system_message = next(
            message for message in model.messages[0] if isinstance(message, SystemMessage)
        )
        assert (
            "# Skills\n"
            "Use the `skill` tool to read a skill's full instructions.\n"
            "A skill the user references arrives with its body in their message, "
            "so it needs no `skill` tool call.\n"
            "- planning: Plan work before changing files."
        ) in system_message.text
        assert "These are the detailed planning instructions." not in system_message.text
        assert [tool.name for tool in model.bound_tools[0]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="skill-1",
            name="skill",
            output="These are the detailed planning instructions.",
            error=False,
        )

    asyncio.run(scenario())


def test_skill_tool_reads_one_of_a_skills_other_files_and_refuses_a_path_outside_it(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        planning = _write_skill(
            instance.path / "skills",
            directory="planning",
            name="planning",
            description="Plan work before changing files.",
            body="Read references/steps.md.",
        )
        (planning.parent / "references").mkdir()
        (planning.parent / "references" / "steps.md").write_text("Every step.", encoding="utf-8")
        _write_skill(
            instance.path / "skills",
            directory="secret",
            name="secret",
            description="Another skill.",
            body="Not planning's.",
        )
        calls = {
            "inside": "references/steps.md",
            "missing": "references/none.md",
            "outside": "../secret/SKILL.md",
        }
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "planning", "file": file},
                            "id": call_id,
                            "type": "tool_call",
                        }
                        for call_id, file in calls.items()
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        results = {
            event.payload.call_id: (event.payload.output, event.payload.error)
            for event in events
            if isinstance(event.payload, ToolResult)
        }
        assert results == {
            "inside": ("Every step.", False),
            "missing": (
                'SkillFileError: Skill "planning" has no file "references/none.md".',
                True,
            ),
            "outside": (
                'SkillFileError: "../secret/SKILL.md" is outside the folder of skill "planning".',
                True,
            ),
        }

    asyncio.run(scenario())


def test_skills_follow_source_order_and_instance_skill_shadows_workspace(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        original = _instance(tmp_path)
        instance_path = original.path
        workspace_path = instance_path / "workspace"
        (instance_path / "memory").mkdir()
        (instance_path / "memory" / "profile.md").write_text(
            "USER PROFILE",
            encoding="utf-8",
        )
        (workspace_path / "AGENTS.md").write_text("WORKSPACE RULES", encoding="utf-8")
        (instance_path / "kinby.toml").write_text(
            f'id = "test"\n\n[models]\nmain = "{_MODEL}"\n\n'
            "[workspace.conventions]\n"
            "enabled = true\n"
            'instructions = ["AGENTS.md"]\n'
            'skills = [".agents/skills", "team-skills"]\n',
            encoding="utf-8",
        )
        _write_skill(
            instance_path / "skills",
            directory="a-first",
            name="instance-first",
            description="First instance skill.",
            body="First body.",
        )
        _write_skill(
            instance_path / "skills",
            directory="b-shared",
            name="shared",
            description="Instance copy.",
            body="Instance shared body.",
        )
        _write_skill(
            workspace_path / ".agents" / "skills",
            directory="a-shared",
            name="shared",
            description="Hidden workspace copy.",
            body="Workspace shared body.",
        )
        _write_skill(
            workspace_path / ".agents" / "skills",
            directory="b-first",
            name="workspace-first",
            description="First workspace directory.",
            body="First workspace body.",
        )
        _write_skill(
            workspace_path / "team-skills",
            directory="only",
            name="workspace-second",
            description="Second workspace directory.",
            body="Second workspace body.",
        )
        instance = load_instance(instance_path)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "shared"},
                            "id": "shared-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        system_message = next(
            message for message in model.messages[0] if isinstance(message, SystemMessage)
        )
        ordered_text = (
            "WORKSPACE RULES",
            "- instance-first: First instance skill.",
            "- shared: Instance copy.",
            "- workspace-first: First workspace directory.",
            "- workspace-second: Second workspace directory.",
            "USER PROFILE",
        )
        positions = [system_message.text.index(text) for text in ordered_text]
        assert positions == sorted(positions)
        assert "Hidden workspace copy." not in system_message.text
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result.output == "Instance shared body."

    asyncio.run(scenario())


def test_unknown_skill_returns_a_tool_error(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "missing"},
                            "id": "missing-skill",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Recovered"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="missing-skill",
            name="skill",
            output='SkillNotFoundError: Skill "missing" is not available in this turn.',
            error=True,
        )

    asyncio.run(scenario())


def test_adding_a_skill_between_turns_updates_the_second_catalogue(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        model = ScriptedModel(
            [
                AIMessageChunk(content="First done"),
                AIMessageChunk(content="Second done"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        _, sequence = await _turn_events(dispatcher, thread_id, "First")
        _write_skill(
            instance.path / "skills",
            directory="fresh",
            name="fresh",
            description="Added after the first turn.",
            body="Fresh instructions.",
        )
        await _turn_events(dispatcher, thread_id, "Second", sequence)

        system_prompts = [
            next(message.text for message in call if isinstance(message, SystemMessage))
            for call in model.messages
        ]
        assert "- fresh: Added after the first turn." not in system_prompts[0]
        assert "- fresh: Added after the first turn." in system_prompts[1]

    asyncio.run(scenario())


def test_invalid_skill_frontmatter_warns_and_skips_the_files(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        skills_path = instance.path / "skills"
        without_frontmatter = skills_path / "plain" / "SKILL.md"
        without_frontmatter.parent.mkdir(parents=True)
        without_frontmatter.write_text("Plain instructions.", encoding="utf-8")
        without_name = skills_path / "unnamed" / "SKILL.md"
        without_name.parent.mkdir(parents=True)
        without_name.write_text(
            """---
description: Missing its name.
---

Unnamed instructions.
""",
            encoding="utf-8",
        )
        without_description = skills_path / "undescribed" / "SKILL.md"
        without_description.parent.mkdir(parents=True)
        without_description.write_text(
            """---
name: undescribed
---

Instructions without a description.
""",
            encoding="utf-8",
        )
        model = ScriptedModel([AIMessageChunk(content="Done")])

        events = await _start_turn(instance, model)

        warnings = [event.payload for event in events if isinstance(event.payload, Warning)]
        assert warnings == [
            Warning(
                sources=(str(without_frontmatter),),
                message="Skill frontmatter is missing.",
            ),
            Warning(
                sources=(str(without_description),),
                message='Skill frontmatter must contain "description".',
            ),
            Warning(
                sources=(str(without_name),),
                message='Skill frontmatter must contain "name".',
            ),
        ]
        system_message = next(
            message for message in model.messages[0] if isinstance(message, SystemMessage)
        )
        assert "- undescribed" not in system_message.text

    asyncio.run(scenario())


def test_unreadable_skill_file_warns_and_skips_the_file(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        skills_path = instance.path / "skills"
        unreadable = skills_path / "binary" / "SKILL.md"
        unreadable.parent.mkdir(parents=True)
        unreadable.write_bytes(b"\xff\xfe not utf-8")
        _write_skill(
            skills_path,
            directory="readable",
            name="readable",
            description="Still loads.",
            body="Readable body.",
        )
        model = ScriptedModel([AIMessageChunk(content="Done")])

        events = await _start_turn(instance, model)

        warning = next(event.payload for event in events if isinstance(event.payload, Warning))
        assert warning.sources == (str(unreadable),)
        assert "decode" in warning.message
        system_message = next(
            message for message in model.messages[0] if isinstance(message, SystemMessage)
        )
        assert "- readable: Still loads." in system_message.text

    asyncio.run(scenario())


def test_same_tier_duplicate_skill_names_warn_with_both_sources(tmp_path: Path) -> None:
    async def scenario() -> None:
        original = _instance(tmp_path)
        instance_path = original.path
        workspace_path = instance_path / "workspace"
        (instance_path / "kinby.toml").write_text(
            f'id = "test"\n\n[models]\nmain = "{_MODEL}"\n\n'
            "[workspace.conventions]\n"
            "enabled = true\n"
            'skills = [".agents/skills", "team-skills"]\n',
            encoding="utf-8",
        )
        instance_first = _write_skill(
            instance_path / "skills",
            directory="a-first",
            name="instance-shared",
            description="First instance skill.",
            body="First body.",
        )
        instance_second = _write_skill(
            instance_path / "skills",
            directory="b-second",
            name="instance-shared",
            description="Second instance skill.",
            body="Second body.",
        )
        workspace_first = _write_skill(
            workspace_path / ".agents" / "skills",
            directory="first",
            name="workspace-shared",
            description="First workspace skill.",
            body="First body.",
        )
        workspace_second = _write_skill(
            workspace_path / "team-skills",
            directory="second",
            name="workspace-shared",
            description="Second workspace skill.",
            body="Second body.",
        )
        instance = load_instance(instance_path)
        model = ScriptedModel([AIMessageChunk(content="Done")])

        events = await _start_turn(instance, model)

        warnings = [event.payload for event in events if isinstance(event.payload, Warning)]
        assert warnings == [
            Warning(
                sources=(str(instance_first), str(instance_second)),
                message='Skill "instance-shared" is declared by both sources.',
            ),
            Warning(
                sources=(str(workspace_first), str(workspace_second)),
                message='Skill "workspace-shared" is declared by both sources.',
            ),
        ]
        system_message = next(
            message for message in model.messages[0] if isinstance(message, SystemMessage)
        )
        assert "- instance-shared: First instance skill." in system_message.text
        assert "Second instance skill." not in system_message.text
        assert "- workspace-shared: First workspace skill." in system_message.text
        assert "Second workspace skill." not in system_message.text

    asyncio.run(scenario())


def test_skill_body_is_fixed_for_the_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        skill_path = _write_skill(
            instance.path / "skills",
            directory="stable",
            name="stable",
            description="Keep one turn consistent.",
            body="Original instructions.",
        )

        class EditingModel(ScriptedModel):
            async def astream(
                self,
                messages: Sequence[BaseMessage],
            ) -> AsyncIterator[AIMessageChunk]:
                if not self.messages:
                    skill_path.write_text("Changed after prompt assembly.", encoding="utf-8")
                async for chunk in super().astream(messages):
                    yield chunk

        model = EditingModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "stable"},
                            "id": "stable-skill",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result.output == "Original instructions."
        assert not result.error

    asyncio.run(scenario())


def test_core_skill_tool_warns_and_replaces_a_namesake_plugin(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        plugin_path = instance.path / "tools" / "skill.py"
        plugin_path.write_text(
            '''from kinby.plugins import tool

@tool(write=False)
def skill(name: str) -> str:
    """Return a plugin result."""
    return "plugin"
''',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "skill",
                            "args": {"name": "missing"},
                            "id": "core-skill",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        events = await _start_turn(instance, model)

        warning = next(event.payload for event in events if isinstance(event.payload, Warning))
        assert warning.sources[0] == str(plugin_path)
        assert Path(warning.sources[1]).name == "skills.py"
        assert warning.message == 'Plugin tool "skill" was replaced by the core tool.'
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result.output == (
            'SkillNotFoundError: Skill "missing" is not available in this turn.'
        )
        assert result.error

    asyncio.run(scenario())


def test_editing_and_deleting_a_tool_file_changes_the_next_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        tool_path = instance.path / "tools" / "version.py"
        tool_path.write_text(
            """from kinby.plugins import tool

@tool(write=False)
def version() -> str:
    \"\"\"Return the tool version.\"\"\"
    return \"one\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "version", "args": {}, "id": "first", "type": "tool_call"}
                    ],
                ),
                AIMessageChunk(content="First done"),
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "version", "args": {}, "id": "second", "type": "tool_call"}
                    ],
                ),
                AIMessageChunk(content="Second done"),
                AIMessageChunk(content="No tool"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        first, sequence = await _turn_events(dispatcher, thread_id, "First")
        tool_path.write_text(
            tool_path.read_text(encoding="utf-8").replace('return "one"', 'return "two"'),
            encoding="utf-8",
        )
        second, sequence = await _turn_events(dispatcher, thread_id, "Second", sequence)
        tool_path.unlink()
        third, _ = await _turn_events(dispatcher, thread_id, "Third", sequence)

        results = [
            event.payload.output
            for event in [*first, *second]
            if isinstance(event.payload, ToolResult)
        ]
        assert results == ["one", "two"]
        assert [tool.name for tool in model.bound_tools[0]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "version",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        assert [tool.name for tool in model.bound_tools[1]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "version",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        assert [tool.name for tool in model.bound_tools[2]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        assert not any(isinstance(event.payload, ToolCall) for event in third)

    asyncio.run(scenario())


def test_syntax_errors_warn_for_each_file_and_keep_the_previous_tool_set(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        (instance.path / "tools" / "stable.py").write_text(
            """from kinby.plugins import tool

@tool(write=False)
def stable() -> str:
    \"\"\"Return a stable result.\"\"\"
    return \"still works\"
""",
            encoding="utf-8",
        )

        def call(call_id: str) -> AIMessageChunk:
            return AIMessageChunk(
                content="",
                tool_calls=[{"name": "stable", "args": {}, "id": call_id, "type": "tool_call"}],
            )

        model = ScriptedModel(
            [
                call("first"),
                AIMessageChunk(content="First done"),
                call("second"),
                AIMessageChunk(content="Second done"),
                call("third"),
                AIMessageChunk(content="Third done"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        _, sequence = await _turn_events(dispatcher, thread_id, "First")
        fresh_source = instance.path / "tools" / "fresh.py"
        fresh_source.write_text(
            """from pathlib import Path

from kinby.plugins import tool

counter = Path(__file__).with_suffix(".count")
loads = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
counter.write_text(str(loads + 1), encoding="utf-8")

@tool(write=False)
def fresh() -> str:
    \"\"\"Return a fresh result.\"\"\"
    return \"fresh\"
""",
            encoding="utf-8",
        )
        broken = [instance.path / "tools" / name for name in ("broken.py", "also_broken.py")]
        for path in broken:
            path.write_text("def broken(:\n", encoding="utf-8")
        events, sequence = await _turn_events(dispatcher, thread_id, "Second", sequence)
        again, _ = await _turn_events(dispatcher, thread_id, "Third", sequence)

        warnings = [event.payload for event in events if isinstance(event.payload, Warning)]
        assert [warning.sources for warning in warnings] == [
            (str(path),) for path in sorted(broken)
        ]
        assert all("SyntaxError" in warning.message for warning in warnings)
        assert [tool.name for tool in model.bound_tools[1]] == [
            "code_write",
            "forget",
            "memory_open",
            "memory_search",
            "remember",
            "reminder_cancel",
            "reminder_create",
            "reminder_list",
            "reminder_update",
            "repository_commands_write",
            "routine_delete",
            "routine_list",
            "routine_read",
            "routine_set_enabled",
            "routine_write",
            "skill",
            "skill_delete",
            "skill_write",
            "stable",
            "view_delete",
            "view_edit",
            "view_list",
            "view_patch",
            "view_read",
            "view_write",
        ]
        repeated = [event.payload for event in again if isinstance(event.payload, Warning)]
        assert [warning.sources for warning in repeated] == [
            (str(path),) for path in sorted(broken)
        ]
        assert fresh_source.with_suffix(".count").read_text(encoding="utf-8") == "1"
        assert any(
            isinstance(event.payload, ToolResult)
            and event.payload.output == "still works"
            and not event.payload.error
            for event in events
        )

    asyncio.run(scenario())


def test_duplicate_tool_name_warns_with_both_sources_and_keeps_the_previous_set(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        first_source = instance.path / "tools" / "first.py"
        first_source.write_text(
            """from kinby.plugins import tool

@tool(write=False)
def shared() -> str:
    \"\"\"Return the first result.\"\"\"
    return \"first\"
""",
            encoding="utf-8",
        )

        def call(call_id: str) -> AIMessageChunk:
            return AIMessageChunk(
                content="",
                tool_calls=[{"name": "shared", "args": {}, "id": call_id, "type": "tool_call"}],
            )

        model = ScriptedModel(
            [
                call("before"),
                AIMessageChunk(content="Before"),
                call("after"),
                AIMessageChunk(content="After"),
                call("again"),
                AIMessageChunk(content="Again"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)
        _, sequence = await _turn_events(dispatcher, thread_id, "Before duplicate")
        second_source = instance.path / "tools" / "second.py"
        second_source.write_text(
            """from pathlib import Path

from kinby.plugins import tool

counter = Path(__file__).with_suffix(".count")
loads = int(counter.read_text(encoding="utf-8")) if counter.exists() else 0
counter.write_text(str(loads + 1), encoding="utf-8")

@tool(write=False)
def shared() -> str:
    \"\"\"Return the second result.\"\"\"
    return \"second\"
""",
            encoding="utf-8",
        )

        events, sequence = await _turn_events(dispatcher, thread_id, "After duplicate", sequence)
        await _turn_events(dispatcher, thread_id, "Duplicate remains", sequence)

        warning = next(event.payload for event in events if isinstance(event.payload, Warning))
        assert warning.sources == (str(first_source), str(second_source))
        assert warning.message == 'Tool "shared" is exported by both sources.'
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result.output == "first"
        assert not result.error
        assert second_source.with_suffix(".count").read_text(encoding="utf-8") == "1"

    asyncio.run(scenario())


def test_tool_loop_usage_accumulates_within_a_turn_and_resets_next_turn(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "missing", "args": {}, "id": "missing", "type": "tool_call"}
                    ],
                    usage_metadata={"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
                ),
                AIMessageChunk(
                    content="First done",
                    usage_metadata={"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
                ),
                AIMessageChunk(
                    content="Second done",
                    usage_metadata={"input_tokens": 7, "output_tokens": 4, "total_tokens": 11},
                ),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        first, sequence = await _turn_events(dispatcher, thread_id, "First")
        second, _ = await _turn_events(dispatcher, thread_id, "Second", sequence)

        first_completed = next(
            event.payload for event in first if isinstance(event.payload, TurnCompleted)
        )
        second_completed = next(
            event.payload for event in second if isinstance(event.payload, TurnCompleted)
        )
        assert first_completed == TurnCompleted(
            input_tokens=7, output_tokens=4, cost=first_completed.cost
        )
        assert second_completed == TurnCompleted(
            input_tokens=7, output_tokens=4, cost=second_completed.cost
        )

    asyncio.run(scenario())


def test_tool_context_is_injected_and_hidden_from_the_model_schema(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        (instance.path / "tools" / "where.py").write_text(
            """from __future__ import annotations

from kinby.plugins import ToolContext, tool

@tool(write=False)
def where(label: str, context: ToolContext) -> str:
    \"\"\"Return where this tool is running.\"\"\"
    return f\"{label}|{context.instance.manifest.id}|{context.workspace}|{context.thread_id}\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "where",
                            "args": {"label": "here"},
                            "id": "where-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Located"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)

        events, _ = await _turn_events(dispatcher, thread_id, "Where are you?")

        where = next(tool for tool in model.bound_tools[0] if tool.name == "where")
        assert where.args == {"label": {"title": "Label", "type": "string"}}
        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="where-1",
            name="where",
            output=f"here|test|{instance.manifest.workspace.path}|{thread_id}",
            error=False,
        )

    asyncio.run(scenario())


def test_unknown_tool_returns_an_error_to_the_model_and_the_turn_completes(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "missing", "args": {}, "id": "missing-1", "type": "tool_call"}
                    ],
                ),
                AIMessageChunk(content="Recovered"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert result == ToolResult(
            call_id="missing-1",
            name="missing",
            output='Tool "missing" is not available in this turn.',
            error=True,
        )
        tool_message = model.messages[1][-1]
        assert isinstance(tool_message, ToolMessage)
        assert tool_message.status == "error"
        assert isinstance(events[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_raised_tool_exception_is_an_error_result_and_the_turn_completes(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        (instance.path / "tools" / "fail.py").write_text(
            """from kinby.plugins import tool

@tool(write=False)
def fail() -> str:
    \"\"\"Raise a tool failure.\"\"\"
    raise ValueError(\"bad weather\")
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[{"name": "fail", "args": {}, "id": "fail-1", "type": "tool_call"}],
                ),
                AIMessageChunk(content="Handled"),
            ]
        )

        events = await _start_turn(instance, model)

        result = next(event.payload for event in events if isinstance(event.payload, ToolResult))
        assert _without_duration(result) == ToolResult(
            call_id="fail-1",
            name="fail",
            output="ValueError: bad weather",
            error=True,
        )
        assert isinstance(events[-1].payload, TurnCompleted)

    asyncio.run(scenario())


def test_interrupt_during_a_tool_loop_stops_before_the_next_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=False)
        (instance.path / "tools" / "loop.py").write_text(
            """import time

from kinby.plugins import tool

@tool(write=False)
def slow() -> str:
    \"\"\"Wait before returning.\"\"\"
    time.sleep(1)
    return \"slow\"

@tool(write=False)
def second() -> str:
    \"\"\"Return the second result.\"\"\"
    return \"second\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {"name": "slow", "args": {}, "id": "slow-1", "type": "tool_call"},
                        {
                            "name": "second",
                            "args": {},
                            "id": "second-1",
                            "type": "tool_call",
                        },
                    ],
                ),
                AIMessageChunk(content="Recovered"),
            ]
        )
        dispatcher, thread_id = await _session(instance, model)
        accepted = await dispatcher.dispatch(
            "thread.turn.start",
            {"thread_id": thread_id, "message": "Run both"},
            {Scope.THREAD_OPERATE},
        )
        assert isinstance(accepted, AcceptedResult)
        subscription = await thread_events(dispatcher, {"thread_id": thread_id})
        events: list[Event] = []
        while not any(isinstance(event.payload, ToolCall) for event in events):
            event = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
            assert isinstance(event, Event)
            events.append(event)

        interrupted = await dispatcher.dispatch(
            "thread.turn.interrupt",
            {"thread_id": thread_id},
            {Scope.THREAD_OPERATE},
        )
        assert isinstance(interrupted, AcceptedResult)
        while not any(isinstance(event.payload, TurnInterrupted) for event in events):
            event = await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
            assert isinstance(event, Event)
            events.append(event)
        await subscription.aclose()

        calls = [event.payload.name for event in events if isinstance(event.payload, ToolCall)]
        assert calls == ["slow", "second"]
        assert not any(
            isinstance(event.payload, ToolResult) and event.payload.name == "second"
            for event in events
        )
        assert isinstance(events[-1].payload, TurnInterrupted)

        recovered, _ = await _turn_events(
            dispatcher,
            thread_id,
            "Continue",
            events[-1].sequence,
        )
        assert isinstance(recovered[-1].payload, TurnCompleted)
        assert [
            message.content
            for message in model.messages[-1]
            if not isinstance(message, SystemMessage)
        ] == ["Continue"]

    asyncio.run(scenario())
