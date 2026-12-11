import asyncio
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.tools import StructuredTool

from kinby.contracts import (
    ApprovalDecision,
    ApprovalRequested,
    Event,
    GateDecider,
    GateOutcome,
    MessageDelta,
    Payload,
    PermissionMode,
    SystemPrompt,
    ToolCall,
    ToolGated,
    ToolResult,
)
from kinby.core.events import EventLog
from kinby.core.gate import evaluate
from kinby.core.protected_paths import PROTECTED_PATHS
from kinby.core.turn_runner import LangGraphRunner
from kinby.core.turns import (
    ApprovalAnswer,
    ParkedTurn,
    PreparedTurnRequest,
    TurnContext,
    TurnOutcome,
    TurnResult,
)
from kinby.instance import Instance, load_instance
from kinby.instance.permissions import SHIPPED_POLICY, BashPolicy, GatePolicy, PermissionsError
from kinby.plugins import Tool
from kinby.plugins.defaults.files import edit, write

_MODEL = "openai:gpt-5"


class ScriptedModel:
    def __init__(self, responses: Iterable[AIMessageChunk]) -> None:
        self._responses = iter(responses)

    def bind_tools(self, tools: Sequence[StructuredTool]) -> ScriptedModel:
        return self

    async def astream(self, messages: Sequence[BaseMessage]) -> AsyncIterator[AIMessageChunk]:
        yield next(self._responses)


def _instance(tmp_path: Path, *, defaults: bool = False) -> Instance:
    instance_path = tmp_path / "instance"
    instance_path.mkdir()
    (instance_path / "tools").mkdir()
    (instance_path / "workspace").mkdir()
    tools = "" if defaults else "\n[tools]\ndefaults = false\n"
    (instance_path / "kinby.toml").write_text(
        f'id = "test"\n\n[models]\nmain = "{_MODEL}"\n{tools}',
        encoding="utf-8",
    )
    return load_instance(instance_path)


def _write_store_tool(instance: Instance) -> None:
    (instance.path / "tools" / "store.py").write_text(
        """from pathlib import Path

from kinby.plugins import tool

@tool(write=True, paths=("path",))
def store(path: str, content: str) -> str:
    \"\"\"Store text at one path.\"\"\"
    Path(path).write_text(content, encoding="utf-8")
    return content
""",
        encoding="utf-8",
    )


async def _run(
    instance: Instance,
    model: ScriptedModel,
) -> tuple[TurnResult, list[Payload]]:
    runner = LangGraphRunner(
        instance,
        model_factory=lambda _: model,
    )
    return await _run_turn(runner)


async def _run_turn(runner: LangGraphRunner) -> tuple[TurnResult, list[Payload]]:
    preparation = runner.prepare_for_turn()
    thread_id = uuid4()
    turn_id = uuid4()
    payloads: list[Payload] = []

    async def emit(payload: Payload) -> Event:
        payloads.append(payload)
        return Event(
            sequence=len(payloads),
            thread_id=thread_id,
            turn_id=turn_id,
            payload=payload,
            timestamp=datetime.now(UTC),
        )

    result = await runner.run(
        PreparedTurnRequest(
            thread_id=thread_id,
            turn_id=turn_id,
            message="Remember this",
            model=preparation.model,
            permission_mode=preparation.default_mode,
            system_prompt=SystemPrompt("System prompt"),
        ),
        TurnContext(preparation.budgets, emit),
    )
    return result, payloads


def test_ask_rule_parks_with_the_tool_call_details(tmp_path: Path) -> None:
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
                            "id": "write-1",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, ParkedTurn)
        approval = next(payload for payload in payloads if isinstance(payload, ApprovalRequested))
        assert approval == ApprovalRequested(
            approval_id=approval.approval_id,
            name="write_note",
            arguments={"note": "remember me"},
            rule="mode.ask.write",
        )

    asyncio.run(scenario())


def test_allow_rule_runs_a_read_only_tool_without_approval(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / "tools" / "weather.py").write_text(
            """from kinby.plugins import tool

@tool(write=False)
def weather(city: str) -> str:
    \"\"\"Return the weather for one city.\"\"\"
    return f\"Clear in {city}\"
""",
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "weather",
                            "args": {"city": "Quito"},
                            "id": "weather-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Clear skies"),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)
        tool_events = [
            payload
            for payload in payloads
            if isinstance(payload, ToolCall | ToolGated | ToolResult)
        ]
        assert tool_events[:2] == [
            ToolCall(
                call_id="weather-1",
                name="weather",
                arguments={"city": "Quito"},
                write=False,
            ),
            ToolGated(
                call_id="weather-1",
                name="weather",
                action=GateOutcome.ALLOW,
                rule="mode.ask.read",
                decided_by=GateDecider.POLICY,
            ),
        ]
        result_event = tool_events[2]
        assert isinstance(result_event, ToolResult)
        assert result_event.output == "Clear in Quito"
        assert result_event.error is False
        assert result_event.duration_ms is not None
        assert result_event.duration_ms >= 0

    asyncio.run(scenario())


def test_deny_rule_returns_an_error_and_the_turn_continues(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write one note.\"\"\"
    (context.workspace / "ran.txt").write_text(note, encoding="utf-8")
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
                AIMessageChunk(content="I will not write it."),
            ]
        )
        (instance.path / "permissions.toml").write_text(
            'mode = "read-only"\n',
            encoding="utf-8",
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert not marker.exists()
        assert [
            payload
            for payload in payloads
            if isinstance(payload, ToolCall | ToolGated | ToolResult)
        ] == [
            ToolCall(
                call_id="write-1",
                name="write_note",
                arguments={"note": "remember me"},
                write=True,
            ),
            ToolGated(
                call_id="write-1",
                name="write_note",
                action=GateOutcome.DENY,
                rule="mode.read-only.write",
                decided_by=GateDecider.POLICY,
            ),
            ToolResult(
                call_id="write-1",
                name="write_note",
                output='Tool "write_note" was denied by policy rule "mode.read-only.write".',
                error=True,
            ),
        ]
        assert MessageDelta(text="I will not write it.") in payloads

    asyncio.run(scenario())


def test_missing_tool_is_recorded_as_a_write_without_a_duration(tmp_path: Path) -> None:
    async def scenario() -> None:
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "missing",
                            "args": {},
                            "id": "missing-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Recovered"),
            ]
        )

        result, payloads = await _run(_instance(tmp_path), model)

        assert isinstance(result, TurnOutcome)
        assert [
            payload
            for payload in payloads
            if isinstance(payload, ToolCall | ToolGated | ToolResult)
        ] == [
            ToolCall(call_id="missing-1", name="missing", arguments={}, write=True),
            ToolGated(
                call_id="missing-1",
                name="missing",
                action=GateOutcome.ALLOW,
                rule="mode.ask.read",
                decided_by=GateDecider.POLICY,
            ),
            ToolResult(
                call_id="missing-1",
                name="missing",
                output='Tool "missing" is not available in this turn.',
                error=True,
            ),
        ]

    asyncio.run(scenario())


def test_tool_override_allows_one_plugin_write_without_changing_the_preset(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write one note.\"\"\"
    (context.workspace / \"ran.txt\").write_text(note, encoding=\"utf-8\")
    return note
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            '[tools]\nwrite_note = "allow"\n',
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

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert marker.read_text(encoding="utf-8") == "remember me"
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def test_full_access_allows_bash_with_a_full_access_ceiling(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def bash(command: str, context: ToolContext) -> str:
    \"\"\"Run one test command.\"\"\"
    (context.workspace / \"ran.txt\").write_text(command, encoding=\"utf-8\")
    return command
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            'mode = "full-access"\nceiling = "full-access"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "touch ran.txt"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert marker.read_text(encoding="utf-8") == "touch ran.txt"
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        ("rm -rf /instance", "bash.deny[0]"),
        ("printf x\nrm -rf /instance", "bash.deny[0]"),
        ("git reset --hard HEAD~1", "bash.deny[1]"),
        ("git push --force origin main", "bash.deny[2]"),
    ],
)
def test_shipped_bash_rule_denies_disasters_in_full_access_and_turn_continues(
    tmp_path: Path,
    command: str,
    rule: str,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def bash(command: str, context: ToolContext) -> str:
    \"\"\"Run one test command.\"\"\"
    (context.workspace / \"ran.txt\").write_text(command, encoding=\"utf-8\")
    return command
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            'mode = "full-access"\nceiling = "full-access"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": command},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="I will not run it."),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert not marker.exists()
        assert next(
            payload for payload in payloads if isinstance(payload, ToolResult)
        ) == ToolResult(
            call_id="bash-1",
            name="bash",
            output=f'Tool "bash" was denied by policy rule "{rule}".',
            error=True,
        )
        assert MessageDelta(text="I will not run it.") in payloads

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "mode",
    [PermissionMode.ASK, PermissionMode.AUTO, PermissionMode.FULL_ACCESS],
)
def test_bash_ask_rule_parks_in_every_mode_above_read_only(
    tmp_path: Path,
    mode: PermissionMode,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import tool

@tool(write=True)
def bash(command: str) -> str:
    \"\"\"Run one test command.\"\"\"
    return command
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
                            "args": {"command": "deploy production"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        )
        gate_policy = None
        if mode is PermissionMode.AUTO:
            gate_policy = GatePolicy(
                mode=mode,
                bash=BashPolicy(ask=(r"^deploy production$",)),
            )
        else:
            (instance.path / "permissions.toml").write_text(
                (f'mode = "{mode.value}"\n\n[bash]\nask = ["^deploy production$"]\n'),
                encoding="utf-8",
            )
        runner = LangGraphRunner(
            instance,
            model_factory=lambda _: model,
            gate_policy=gate_policy,
        )

        result, payloads = await _run_turn(runner)

        assert isinstance(result, ParkedTurn)
        approval = next(payload for payload in payloads if isinstance(payload, ApprovalRequested))
        assert approval == ApprovalRequested(
            approval_id=approval.approval_id,
            name="bash",
            arguments={"command": "deploy production"},
            rule="bash.ask[0]",
        )

    asyncio.run(scenario())


_OWN_DENY = "deny = ['^deploy production$']\n"
_REPEATED_DENY = (
    "deny = [\n"
    "    '''(?:^|[;&|\\n]\\s*)rm\\s+-rf\\s+(?:/instance|\\$\\{?KINBY_INSTANCE\\}?)(?:/|\\s|$)''',\n"
    "    '''\\bgit\\s+(?:reset\\s+--hard|rebase|filter-branch)\\b''',\n"
    "    '''\\bgit\\s+push\\b[^\\n]*(?:--force(?:-with-lease)?|-f(?:\\s|$))''',\n"
    "    '^deploy production$',\n"
    "]\n"
)


@pytest.mark.parametrize("deny", [_OWN_DENY, _REPEATED_DENY], ids=["own", "repeating-shipped"])
@pytest.mark.parametrize(
    ("command", "rule"),
    [("git push --force origin main", "bash.deny[2]"), ("deploy production", "bash.deny[3]")],
)
def test_a_files_own_deny_patterns_add_to_the_shipped_ones(
    tmp_path: Path, deny: str, command: str, rule: str
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def bash(command: str, context: ToolContext) -> str:
    \"\"\"Run one test command.\"\"\"
    (context.workspace / \"ran.txt\").write_text(command, encoding=\"utf-8\")
    return command
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            f'mode = "full-access"\n\n[bash]\n{deny}',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": command},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="I will not run it."),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert not marker.exists()
        assert next(
            payload for payload in payloads if isinstance(payload, ToolResult)
        ) == ToolResult(
            call_id="bash-1",
            name="bash",
            output=f'Tool "bash" was denied by policy rule "{rule}".',
            error=True,
        )

    asyncio.run(scenario())


def test_bash_deny_rule_wins_when_ask_rule_also_matches(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import tool

@tool(write=True)
def bash(command: str) -> str:
    \"\"\"Run one test command.\"\"\"
    return command
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            (
                'mode = "full-access"\n\n'
                "[bash]\n"
                'deny = ["^deploy production$"]\n'
                'ask = ["^deploy production$"]\n'
            ),
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "deploy production"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="I will not deploy."),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)
        assert [
            payload
            for payload in payloads
            if isinstance(payload, ToolCall | ToolGated | ToolResult)
        ] == [
            ToolCall(
                call_id="bash-1",
                name="bash",
                arguments={"command": "deploy production"},
                write=True,
            ),
            ToolGated(
                call_id="bash-1",
                name="bash",
                action=GateOutcome.DENY,
                rule="bash.deny[3]",
                decided_by=GateDecider.POLICY,
            ),
            ToolResult(
                call_id="bash-1",
                name="bash",
                output='Tool "bash" was denied by policy rule "bash.deny[3]".',
                error=True,
            ),
        ]

    asyncio.run(scenario())


def test_auto_asks_before_bash(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "bash.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def bash(command: str, context: ToolContext) -> str:
    \"\"\"Run one test command.\"\"\"
    (context.workspace / "ran.txt").write_text(command, encoding="utf-8")
    return command
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            'mode = "auto"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "bash",
                            "args": {"command": "touch ran.txt"},
                            "id": "bash-1",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, ParkedTurn)
        assert not marker.exists()
        assert any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def test_auto_asks_before_a_write_tool_without_path_declarations(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write one note.\"\"\"
    (context.workspace / "ran.txt").write_text(note, encoding="utf-8")
    return note
""",
            encoding="utf-8",
        )
        (instance.path / "permissions.toml").write_text(
            'mode = "auto"\n',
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
                )
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, ParkedTurn)
        assert not marker.exists()
        assert any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def test_auto_allows_an_edit_inside_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        note = instance.manifest.workspace.path / "note.txt"
        note.write_text("before", encoding="utf-8")
        (instance.path / "permissions.toml").write_text(
            'mode = "auto"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "edit",
                            "args": {"path": "note.txt", "old": "before", "new": "after"},
                            "id": "edit-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert note.read_text(encoding="utf-8") == "after"
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)
        call, tool_result = [
            payload for payload in payloads if isinstance(payload, ToolCall | ToolResult)
        ]
        assert call == ToolCall(
            call_id="edit-1",
            name="edit",
            arguments={"path": "note.txt", "old": "before", "new": "after"},
            write=True,
        )
        assert isinstance(tool_result, ToolResult)
        assert tool_result.output == "Edited note.txt."
        assert tool_result.error is False
        assert tool_result.duration_ms is not None

    asyncio.run(scenario())


def test_auto_resolves_declared_paths_against_the_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        workspace_target = instance.manifest.workspace.path / "inside.txt"
        instance_target = instance.path / "inside.txt"
        _write_store_tool(instance)
        (instance.path / "permissions.toml").write_text(
            'mode = "auto"\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(instance.path)
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "store",
                            "args": {"path": "inside.txt", "content": "inside"},
                            "id": "store-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert workspace_target.read_text(encoding="utf-8") == "inside"
        assert not instance_target.exists()
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def test_auto_asks_before_a_write_outside_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        target = instance.path / "outside.txt"
        _write_store_tool(instance)
        (instance.path / "permissions.toml").write_text(
            'mode = "auto"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "store",
                            "args": {"path": str(target), "content": "outside"},
                            "id": "store-1",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, ParkedTurn)
        assert not target.exists()
        approval = next(payload for payload in payloads if isinstance(payload, ApprovalRequested))
        assert approval == ApprovalRequested(
            approval_id=approval.approval_id,
            name="store",
            arguments={"path": str(target), "content": "outside"},
            rule="mode.auto.write",
        )

    asyncio.run(scenario())


def test_full_access_allows_a_write_outside_the_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        target = instance.path / "outside.txt"
        _write_store_tool(instance)
        (instance.path / "permissions.toml").write_text(
            'mode = "full-access"\n',
            encoding="utf-8",
        )
        model = ScriptedModel(
            [
                AIMessageChunk(
                    content="",
                    tool_calls=[
                        {
                            "name": "store",
                            "args": {"path": str(target), "content": "outside"},
                            "id": "store-1",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessageChunk(content="Done"),
            ]
        )

        result, payloads = await _run(instance, model)

        assert isinstance(result, TurnOutcome)
        assert target.read_text(encoding="utf-8") == "outside"
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def _gated(workspace: Path, mode: PermissionMode, path: str, tool: Tool) -> tuple[str, str]:
    """How the shipped policy gates *tool* writing or editing *path* in *workspace*."""
    arguments = {"path": path, "content": "x", "old": "a", "new": "b"}
    call = ToolCall(call_id="call", name=tool.name, arguments=arguments, write=True)
    decision = evaluate(SHIPPED_POLICY, mode, call, tool, workspace)
    return decision.action.value, decision.rule


@pytest.mark.parametrize("tool", [write, edit], ids=["write", "edit"])
@pytest.mark.parametrize("protected", PROTECTED_PATHS)
@pytest.mark.parametrize("beneath", ["", "/inner.txt"], ids=["itself", "beneath"])
def test_auto_asks_and_full_access_allows_a_write_to_a_protected_path(
    tmp_path: Path, tool: Tool, protected: str, beneath: str
) -> None:
    path = protected + beneath

    assert _gated(tmp_path, PermissionMode.AUTO, path, tool) == (
        "ask",
        "mode.auto.protected_path",
    )
    assert _gated(tmp_path, PermissionMode.FULL_ACCESS, path, tool) == (
        "allow",
        "mode.full-access.write",
    )


@pytest.mark.parametrize(
    "path",
    [
        "notes.md",
        ".gitignore",
        ".github/CODEOWNERS",
        ".git/info/exclude",
        ".claude-notes.md",
        "docs/.claude/settings.json",
    ],
)
def test_auto_allows_a_write_beside_the_protected_paths(tmp_path: Path, path: str) -> None:
    assert _gated(tmp_path, PermissionMode.AUTO, path, write) == ("allow", "mode.auto.workspace")


@pytest.mark.parametrize(
    ("link", "target", "path"),
    [
        ("ci", ".github/workflows", "ci/build.yml"),
        ("hooks", ".git/hooks", "hooks/pre-commit"),
        ("servers.json", ".mcp.json", "servers.json"),
        ("docs/agents", ".claude", "docs/agents/settings.json"),
        (".claude", "notes", ".claude/settings.json"),
    ],
    ids=["into-workflows", "into-git-hooks", "onto-mcp-json", "nested-into-claude", "claude-out"],
)
def test_auto_asks_before_a_write_through_a_link_to_or_from_a_protected_path(
    tmp_path: Path, link: str, target: str, path: str
) -> None:
    (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
    if target.endswith(".json"):
        (tmp_path / target).write_text("{}", encoding="utf-8")
    else:
        (tmp_path / target).mkdir()
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / link).symlink_to(tmp_path / target)

    assert _gated(tmp_path, PermissionMode.AUTO, path, write) == (
        "ask",
        "mode.auto.protected_path",
    )
    assert _gated(tmp_path, PermissionMode.FULL_ACCESS, path, edit) == (
        "allow",
        "mode.full-access.write",
    )


def test_auto_asks_before_a_write_by_absolute_path_through_a_linked_workspace(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    (real / "notes").mkdir(parents=True)
    (real / ".claude").symlink_to(real / "notes")
    workspace = tmp_path / "workspace"
    workspace.symlink_to(real)

    assert _gated(
        workspace, PermissionMode.AUTO, str(workspace / ".claude" / "settings.json"), write
    ) == ("ask", "mode.auto.protected_path")


@pytest.mark.parametrize(
    ("link", "target", "protected_path", "sibling_path"),
    [
        (
            ".claude",
            "agent-config",
            "agent-config/settings.json",
            "agent-config-other/settings.json",
        ),
        (".mcp.json", "config/mcp.json", "config/mcp.json", "config/other.json"),
        (".github", "ci-config", "ci-config/workflows/deploy.yml", "ci-config/CODEOWNERS"),
    ],
    ids=["claude-dir", "mcp-file", "github-dir"],
)
def test_auto_asks_before_writing_the_target_of_a_linked_protected_path(
    tmp_path: Path, link: str, target: str, protected_path: str, sibling_path: str
) -> None:
    (tmp_path / target).parent.mkdir(parents=True, exist_ok=True)
    if target.endswith(".json"):
        (tmp_path / target).write_text("{}", encoding="utf-8")
    else:
        (tmp_path / target).mkdir()
    (tmp_path / link).symlink_to(target)

    assert _gated(tmp_path, PermissionMode.AUTO, protected_path, write) == (
        "ask",
        "mode.auto.protected_path",
    )
    assert _gated(tmp_path, PermissionMode.AUTO, protected_path, edit) == (
        "ask",
        "mode.auto.protected_path",
    )
    assert _gated(tmp_path, PermissionMode.FULL_ACCESS, protected_path, write) == (
        "allow",
        "mode.full-access.write",
    )
    assert _gated(tmp_path, PermissionMode.AUTO, sibling_path, write) == (
        "allow",
        "mode.auto.workspace",
    )


def _writes(path: str) -> ScriptedModel:
    return ScriptedModel(
        [
            AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "name": "write",
                        "args": {"path": path, "content": "changed"},
                        "id": "write-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessageChunk(content="Done"),
        ]
    )


@pytest.mark.parametrize("protected", PROTECTED_PATHS)
def test_an_auto_turn_asks_before_writing_a_protected_path(tmp_path: Path, protected: str) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        (instance.path / "permissions.toml").write_text('mode = "auto"\n', encoding="utf-8")

        result, payloads = await _run(instance, _writes(protected))

        assert isinstance(result, ParkedTurn)
        assert not (instance.manifest.workspace.path / protected).exists()
        approval = next(payload for payload in payloads if isinstance(payload, ApprovalRequested))
        assert (approval.name, approval.rule) == ("write", "mode.auto.protected_path")

    asyncio.run(scenario())


@pytest.mark.parametrize("protected", PROTECTED_PATHS)
def test_a_full_access_turn_writes_a_protected_path_unasked(tmp_path: Path, protected: str) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        (instance.path / "permissions.toml").write_text('mode = "full-access"\n', encoding="utf-8")

        result, payloads = await _run(instance, _writes(protected))

        assert isinstance(result, TurnOutcome)
        written = instance.manifest.workspace.path / protected
        assert written.read_text(encoding="utf-8") == "changed"
        assert not any(isinstance(payload, ApprovalRequested) for payload in payloads)

    asyncio.run(scenario())


def test_an_auto_turn_asks_before_writing_through_a_link_into_a_protected_directory(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path, defaults=True)
        workspace = instance.manifest.workspace.path
        (workspace / ".github" / "workflows").mkdir(parents=True)
        (workspace / "ci").symlink_to(workspace / ".github" / "workflows")
        (instance.path / "permissions.toml").write_text('mode = "auto"\n', encoding="utf-8")

        result, payloads = await _run(instance, _writes("ci/build.yml"))

        assert isinstance(result, ParkedTurn)
        assert not (workspace / ".github" / "workflows" / "build.yml").exists()
        approval = next(payload for payload in payloads if isinstance(payload, ApprovalRequested))
        assert approval.rule == "mode.auto.protected_path"

    asyncio.run(scenario())


def test_permissions_are_reloaded_at_each_turn_boundary(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance = _instance(tmp_path)
        marker = instance.manifest.workspace.path / "ran.txt"
        (instance.path / "tools" / "write_note.py").write_text(
            """from kinby.plugins import ToolContext, tool

@tool(write=True)
def write_note(note: str, context: ToolContext) -> str:
    \"\"\"Write one note.\"\"\"
    (context.workspace / \"ran.txt\").write_text(note, encoding=\"utf-8\")
    return note
""",
            encoding="utf-8",
        )
        permissions = instance.path / "permissions.toml"
        permissions.write_text('mode = "ask"\n', encoding="utf-8")
        tool_call = {
            "name": "write_note",
            "args": {"note": "remember me"},
            "id": "write-1",
            "type": "tool_call",
        }
        model = ScriptedModel(
            [
                AIMessageChunk(content="", tool_calls=[tool_call]),
                AIMessageChunk(content="", tool_calls=[tool_call]),
                AIMessageChunk(content="Done"),
            ]
        )
        runner = LangGraphRunner(instance, model_factory=lambda _: model)

        first_result, first_payloads = await _run_turn(runner)
        permissions.write_text('mode = "full-access"\n', encoding="utf-8")
        second_result, second_payloads = await _run_turn(runner)

        assert isinstance(first_result, ParkedTurn)
        assert any(isinstance(payload, ApprovalRequested) for payload in first_payloads)
        assert isinstance(second_result, TurnOutcome)
        assert marker.read_text(encoding="utf-8") == "remember me"
        assert not any(isinstance(payload, ApprovalRequested) for payload in second_payloads)

    asyncio.run(scenario())


def test_malformed_permissions_fail_loudly_at_the_turn_boundary(tmp_path: Path) -> None:
    instance = _instance(tmp_path)
    (instance.path / "permissions.toml").write_text(
        'mode = ["ask"\n',
        encoding="utf-8",
    )
    runner = LangGraphRunner(
        instance,
        model_factory=lambda _: ScriptedModel([]),
    )

    with pytest.raises(PermissionsError, match=r"^permissions\.toml:"):
        runner.prepare_for_turn()


def test_malformed_bash_regex_fails_loudly_at_the_turn_boundary(tmp_path: Path) -> None:
    instance = _instance(tmp_path)
    (instance.path / "permissions.toml").write_text(
        '[bash]\nask = ["["]\n',
        encoding="utf-8",
    )
    runner = LangGraphRunner(
        instance,
        model_factory=lambda _: ScriptedModel([]),
    )

    with pytest.raises(
        PermissionsError,
        match=r"^permissions\.toml: bash\.ask\.0: invalid regex:",
    ):
        runner.prepare_for_turn()


def test_malformed_injected_bash_regex_fails_at_the_turn_boundary(tmp_path: Path) -> None:
    runner = LangGraphRunner(
        _instance(tmp_path),
        model_factory=lambda _: ScriptedModel([]),
        gate_policy=GatePolicy(bash=BashPolicy(ask=("[",))),
    )

    with pytest.raises(
        PermissionsError,
        match=r"^gate policy override: bash\.ask\.0: invalid regex:",
    ):
        runner.prepare_for_turn()


_PREVIEWED_NOTE = """from dataclasses import replace

from kinby.plugins import tool
from kinby.plugins.tools import PreviewRefused

@tool(write=True)
def write_note(note: str) -> str:
    \"\"\"Write one note.\"\"\"
    return note

async def _preview(arguments, instance):
    if arguments["note"] == "first" and (instance.path / "refused").exists():
        raise PreviewRefused("The note is gone.")
    return f"Writes {arguments['note']}."

write_note = replace(write_note, preview=_preview)
"""


@dataclass(frozen=True)
class _NotesTurn:
    """A turn whose one model message asks to write the notes "first" and "second". The first
    note's preview refuses while the instance holds a "refused" file."""

    instance: Instance
    runner: LangGraphRunner
    log: EventLog
    turn: PreparedTurnRequest
    context: TurnContext

    def payloads(self) -> list[Payload]:
        return [event.payload for event in self.log.turn_events(self.turn.turn_id)]


def _notes_turn(tmp_path: Path) -> _NotesTurn:
    instance = _instance(tmp_path)
    (instance.path / "tools" / "write_note.py").write_text(_PREVIEWED_NOTE, encoding="utf-8")
    model = ScriptedModel(
        [
            AIMessageChunk(
                content="",
                tool_calls=[
                    {
                        "name": "write_note",
                        "args": {"note": note},
                        "id": f"write-{note}",
                        "type": "tool_call",
                    }
                    for note in ("first", "second")
                ],
            ),
            AIMessageChunk(content="Done."),
        ]
    )
    log = EventLog(instance.manifest.state_dir)
    runner = LangGraphRunner(instance, event_log=log, model_factory=lambda _: model)
    preparation = runner.prepare_for_turn()
    turn = PreparedTurnRequest(
        thread_id=uuid4(),
        turn_id=uuid4(),
        message="Write two notes.",
        model=preparation.model,
        permission_mode=PermissionMode.ASK,
        system_prompt=SystemPrompt("System prompt"),
    )

    async def emit(payload: Payload) -> Event:
        return await log.append(turn.thread_id, turn.turn_id, payload)

    return _NotesTurn(instance, runner, log, turn, TurnContext(preparation.budgets, emit))


def test_a_resume_asks_again_for_a_call_whose_preview_turned_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        notes = _notes_turn(tmp_path)
        runner, turn, context = notes.runner, notes.turn, notes.context

        assert isinstance(await runner.run(turn, context), ParkedTurn)
        (notes.instance.path / "refused").touch()
        parked = await runner.resume(turn, ApprovalAnswer(ApprovalDecision.APPROVE), context)
        completed = await runner.resume(turn, ApprovalAnswer(ApprovalDecision.DENY), context)

        assert isinstance(parked, ParkedTurn)
        assert isinstance(completed, TurnOutcome)
        payloads = notes.payloads()
        approvals = [payload for payload in payloads if isinstance(payload, ApprovalRequested)]
        assert [(approval.arguments, approval.preview) for approval in approvals] == [
            ({"note": "first"}, "Writes first."),
            ({"note": "second"}, "Writes second."),
        ]
        results = [payload for payload in payloads if isinstance(payload, ToolResult)]
        assert [(result.call_id, result.error) for result in results] == [
            ("write-first", False),
            ("write-second", True),
        ]

    asyncio.run(scenario())


def test_a_resume_keeps_the_refusal_of_a_preview_that_passes_since(tmp_path: Path) -> None:
    async def scenario() -> None:
        notes = _notes_turn(tmp_path)
        runner, turn, context = notes.runner, notes.turn, notes.context
        (notes.instance.path / "refused").touch()

        assert isinstance(await runner.run(turn, context), ParkedTurn)
        (notes.instance.path / "refused").unlink()
        completed = await runner.resume(turn, ApprovalAnswer(ApprovalDecision.APPROVE), context)

        assert isinstance(completed, TurnOutcome)
        payloads = notes.payloads()
        approvals = [payload for payload in payloads if isinstance(payload, ApprovalRequested)]
        assert [approval.arguments for approval in approvals] == [{"note": "second"}]
        gated = [payload for payload in payloads if isinstance(payload, ToolGated)]
        assert [(gate.call_id, gate.action, gate.rule) for gate in gated] == [
            ("write-first", GateOutcome.DENY, "preview.refused"),
            ("write-second", GateOutcome.ALLOW, "mode.ask.write"),
        ]
        results = [payload for payload in payloads if isinstance(payload, ToolResult)]
        assert [(result.call_id, result.output, result.error) for result in results] == [
            ("write-first", "The note is gone.", True),
            ("write-second", "second", False),
        ]

    asyncio.run(scenario())
