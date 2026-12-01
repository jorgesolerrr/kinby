import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Self

from langchain_core.messages import AIMessageChunk, BaseMessage, SystemMessage
from langchain_core.tools import StructuredTool

from kinby.contracts import (
    AcceptedResult,
    Event,
    RoutineName,
    Scope,
    ThreadCreateResult,
    TurnStarted,
)
from kinby.core.dispatcher import Dispatcher, TurnConfig, build_dispatcher
from kinby.core.events import EventLog
from kinby.core.prompt import MEMORY_GUIDANCE, assemble_system_prompt, prompt_version
from kinby.core.turn_runner import LangGraphRunner
from kinby.core.turns import TurnPreparation
from kinby.instance import load_instance
from kinby.plugins.skills import load_skills
from tests.helpers import GRAPH_EVENT_TIMEOUT, every_event, thread_events

_FIXED_TODAY = date(2026, 8, 28)


def _fixed_clock() -> datetime:
    return datetime(2026, 8, 28, 12, tzinfo=UTC)


class MutableClock:
    current = datetime(2026, 8, 28, 12, tzinfo=UTC)

    @classmethod
    def now(cls) -> datetime:
        return cls.current


class ScriptedModel:
    def __init__(self) -> None:
        self.calls: list[tuple[BaseMessage, ...]] = []

    def bind_tools(self, tools: Sequence[StructuredTool]) -> Self:
        return self

    async def astream(
        self,
        messages: Sequence[BaseMessage],
    ) -> AsyncIterator[AIMessageChunk]:
        self.calls.append(tuple(messages))
        yield AIMessageChunk(content="Done")


def _instance_with_prompt_files(tmp_path: Path) -> Path:
    instance_path = tmp_path / "ada"
    workspace_path = instance_path / "workspace"
    memory_path = instance_path / "memory"
    workspace_path.mkdir(parents=True)
    memory_path.mkdir()
    (instance_path / "kinby.toml").write_text(
        'id = "ada"\n'
        'persona_name = "Ada"\n\n'
        '[models]\nmain = "openai:gpt-5"\n\n'
        "[workspace.conventions]\nenabled = true\n"
        'instructions = ["AGENTS.md", "TEAM.md"]\n',
        encoding="utf-8",
    )
    (instance_path / "SYSTEM.md").write_text("INSTANCE BEHAVIOR", encoding="utf-8")
    (workspace_path / "AGENTS.md").write_text("FIRST WORKSPACE RULES", encoding="utf-8")
    (workspace_path / "TEAM.md").write_text("SECOND WORKSPACE RULES", encoding="utf-8")
    (memory_path / "profile.md").write_text("USER PROFILE", encoding="utf-8")
    return instance_path


async def _start_turn(dispatcher: Dispatcher, message: str) -> None:
    created = await dispatcher.dispatch(
        "thread.create",
        {},
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(created, ThreadCreateResult)
    accepted = await dispatcher.dispatch(
        "thread.turn.start",
        {"thread_id": created.id, "message": message},
        {Scope.THREAD_OPERATE},
    )
    assert isinstance(accepted, AcceptedResult)
    subscription = await thread_events(dispatcher, {"thread_id": created.id, "after_sequence": 0})
    for _ in range(3):
        await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
    await subscription.aclose()


def test_model_receives_prompt_sections_in_order_with_environment_last(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = load_instance(_instance_with_prompt_files(tmp_path))
        model = ScriptedModel()
        runner = LangGraphRunner(
            instance,
            model_factory=lambda _: model,
            clock=_fixed_clock,
        )
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
            ),
        )

        await _start_turn(dispatcher, "Hello")

        assert len(model.calls) == 1
        system_messages = [
            message for message in model.calls[0] if isinstance(message, SystemMessage)
        ]
        assert len(system_messages) == 1
        assert model.calls[0][0] is system_messages[0]
        prompt = system_messages[0].text
        ordered_text = (
            "You are a personal AI teammate running on kinby.",
            "INSTANCE BEHAVIOR",
            "FIRST WORKSPACE RULES",
            "SECOND WORKSPACE RULES",
            "# Skills",
            "USER PROFILE",
            "# Environment",
        )
        positions = [prompt.index(text) for text in ordered_text]
        assert positions == sorted(positions)
        assert prompt.endswith(
            "# Environment\n"
            "instance id: ada\n"
            "persona name: Ada\n"
            f"workspace path: {instance.manifest.workspace.path}\n"
            "main model: openai:gpt-5\n"
            "timezone: UTC\n"
            "date: 2026-08-28"
        )

    asyncio.run(scenario())


def test_prompt_files_and_manifest_are_reloaded_between_turns(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance_path = _instance_with_prompt_files(tmp_path)
        instance = load_instance(instance_path)
        model = ScriptedModel()
        runner = LangGraphRunner(instance, model_factory=lambda _: model)
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
            ),
        )
        created = await dispatcher.dispatch(
            "thread.create",
            {},
            {Scope.THREAD_OPERATE},
        )
        assert isinstance(created, ThreadCreateResult)

        after_sequence = 0
        prompt_versions: list[str | None] = []
        for behavior, persona_name in (
            ("FIRST BEHAVIOR", "Ada"),
            ("SECOND BEHAVIOR", "Grace"),
        ):
            (instance_path / "SYSTEM.md").write_text(behavior, encoding="utf-8")
            manifest_path = instance_path / "kinby.toml"
            manifest_text = manifest_path.read_text(encoding="utf-8")
            manifest_path.write_text(
                manifest_text.replace('persona_name = "Ada"', f'persona_name = "{persona_name}"'),
                encoding="utf-8",
            )
            accepted = await dispatcher.dispatch(
                "thread.turn.start",
                {"thread_id": created.id, "message": "Hello"},
                {Scope.THREAD_OPERATE},
            )
            assert isinstance(accepted, AcceptedResult)
            subscription = await thread_events(
                dispatcher, {"thread_id": created.id, "after_sequence": after_sequence}
            )
            events = [
                await asyncio.wait_for(anext(subscription), timeout=GRAPH_EVENT_TIMEOUT)
                for _ in range(4)
            ]
            await subscription.aclose()
            last = events[-1]
            assert isinstance(last, Event)
            after_sequence = last.sequence
            started = events[0]
            assert isinstance(started, Event)
            assert isinstance(started.payload, TurnStarted)
            prompt_versions.append(started.payload.prompt_version)

        system_prompts = [
            next(message.text for message in call if isinstance(message, SystemMessage))
            for call in model.calls
        ]
        assert "FIRST BEHAVIOR" in system_prompts[0]
        assert "SECOND BEHAVIOR" not in system_prompts[0]
        assert "SECOND BEHAVIOR" in system_prompts[1]
        assert "FIRST BEHAVIOR" not in system_prompts[1]
        assert "persona name: Ada" in system_prompts[0]
        assert "persona name: Grace" in system_prompts[1]
        assert all(
            sum(isinstance(message, SystemMessage) for message in call) == 1 for call in model.calls
        )
        assert prompt_versions[0] != prompt_versions[1]

    asyncio.run(scenario())


def test_turn_prompt_version_does_not_change_with_the_date(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance = load_instance(_instance_with_prompt_files(tmp_path))
        event_log = EventLog(instance.manifest.state_dir)
        model = ScriptedModel()
        runner = LangGraphRunner(
            instance,
            event_log=event_log,
            model_factory=lambda _: model,
            clock=MutableClock.now,
        )
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            event_log=event_log,
            turns=TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
            ),
        )
        MutableClock.current = datetime(2026, 8, 28, 12, tzinfo=UTC)

        await _start_turn(dispatcher, "First")
        MutableClock.current = datetime(2026, 8, 29, 12, tzinfo=UTC)
        await _start_turn(dispatcher, "Second")

        versions = [
            event.payload.prompt_version
            for event in every_event(event_log)
            if isinstance(event.payload, TurnStarted)
        ]
        assert versions[0] == versions[1]
        prompts = [
            next(message.text for message in call if isinstance(message, SystemMessage))
            for call in model.calls
        ]
        assert "date: 2026-08-28" in prompts[0]
        assert "date: 2026-08-29" in prompts[1]

    asyncio.run(scenario())


def test_prepared_prompt_does_not_drift_before_the_model_runs(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance_path = _instance_with_prompt_files(tmp_path)
        instance = load_instance(instance_path)
        event_log = EventLog(instance.manifest.state_dir)
        model = ScriptedModel()
        runner = LangGraphRunner(
            instance,
            event_log=event_log,
            model_factory=lambda _: model,
            clock=_fixed_clock,
        )

        def prepare_for_turn(routine: RoutineName | None) -> TurnPreparation:
            preparation = runner.prepare_for_turn()
            (instance_path / "SYSTEM.md").write_text("CHANGED BEHAVIOR", encoding="utf-8")
            return preparation

        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            event_log=event_log,
            turns=TurnConfig(
                prepare_for_turn,
                runner.permission_ceiling,
                runner,
            ),
        )
        skills, _ = load_skills(instance)
        expected_version = prompt_version(
            assemble_system_prompt(instance, skills, _FIXED_TODAY, memory_tools=True)
        )

        await _start_turn(dispatcher, "Hello")

        started = next(
            event.payload
            for event in every_event(event_log)
            if isinstance(event.payload, TurnStarted)
        )
        system_prompt = next(
            message.text for message in model.calls[0] if isinstance(message, SystemMessage)
        )
        assert started.prompt_version == expected_version
        assert "INSTANCE BEHAVIOR" in system_prompt
        assert "CHANGED BEHAVIOR" not in system_prompt

    asyncio.run(scenario())


def test_missing_optional_files_leave_core_sections(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        instance_path = tmp_path / "bare"
        instance_path.mkdir()
        (instance_path / "kinby.toml").write_text(
            'id = "bare"\n\n[models]\nmain = "openai:gpt-5"\n',
            encoding="utf-8",
        )
        instance = load_instance(instance_path)
        model = ScriptedModel()
        runner = LangGraphRunner(
            instance,
            model_factory=lambda _: model,
            clock=_fixed_clock,
        )
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(
                runner.prepare_for_turn,
                runner.permission_ceiling,
                runner,
            ),
        )

        await _start_turn(dispatcher, "Hello")

        system_message = next(
            message for message in model.calls[0] if isinstance(message, SystemMessage)
        )
        assert system_message.text == (
            f"You are a personal AI teammate running on kinby.\n\n{MEMORY_GUIDANCE}\n\n"
            "# Skills\n"
            "Use the `skill` tool to read a skill's full instructions.\n"
            "A skill the user references arrives with its body in their message, "
            "so it needs no `skill` tool call.\n"
            "- write-routine: Draft kinby routine files for recurring or manual work.\n"
            "- write-view: Write a view's page and data. Use when creating or reshaping a "
            "view.\n\n"
            "# Environment\n"
            "instance id: bare\n"
            f"workspace path: {instance.manifest.workspace.path}\n"
            "main model: openai:gpt-5\n"
            "timezone: UTC\n"
            "date: 2026-08-28"
        )

    asyncio.run(scenario())


def test_the_environment_names_the_instance_time_zone_and_no_time_of_day(tmp_path: Path) -> None:
    async def scenario() -> None:
        instance_path = _instance_with_prompt_files(tmp_path)
        with (instance_path / "kinby.toml").open("a", encoding="utf-8") as manifest:
            manifest.write('\n[routines]\ntimezone = "Europe/Madrid"\n')
        instance = load_instance(instance_path)
        model = ScriptedModel()
        runner = LangGraphRunner(
            instance,
            model_factory=lambda _: model,
            clock=lambda: datetime(2026, 8, 28, 12, 34, tzinfo=UTC),
        )
        dispatcher = build_dispatcher(
            instance.manifest.state_dir,
            turns=TurnConfig(runner.prepare_for_turn, runner.permission_ceiling, runner),
        )

        await _start_turn(dispatcher, "Hello")

        prompt = next(
            message.text for message in model.calls[0] if isinstance(message, SystemMessage)
        )
        environment = prompt[prompt.index("# Environment") :]
        assert "timezone: Europe/Madrid\n" in environment
        assert "12:34" not in environment
        assert "14:34" not in environment

    asyncio.run(scenario())


def test_prompt_sections_name_their_sources(tmp_path: Path) -> None:
    instance = load_instance(_instance_with_prompt_files(tmp_path))

    sections = assemble_system_prompt(instance, (), date(2026, 8, 28))

    assert [(section.name, str(section.source)) for section in sections] == [
        ("preamble", "kinby"),
        ("behavior prompt", str(instance.path / "SYSTEM.md")),
        (
            "workspace conventions",
            str(instance.manifest.workspace.path / "AGENTS.md"),
        ),
        (
            "workspace conventions",
            str(instance.manifest.workspace.path / "TEAM.md"),
        ),
        ("skills catalogue", "runtime"),
        ("profile", str(instance.path / "memory" / "profile.md")),
        ("environment", "runtime"),
    ]


def test_a_browser_on_instance_is_told_to_sign_in_from_its_vault_or_report_the_sign_in(
    tmp_path: Path,
) -> None:
    instance_path = _instance_with_prompt_files(tmp_path)
    manifest = instance_path / "kinby.toml"
    manifest.write_text("browser = true\n" + manifest.read_text(encoding="utf-8"), "utf-8")
    instance = load_instance(instance_path)

    sections = assemble_system_prompt(instance, (), date(2026, 8, 28))

    assert [(section.name, str(section.source)) for section in sections][:2] == [
        ("preamble", "kinby"),
        ("browser", "kinby"),
    ]
    assert "browser_profiles" in sections[1].text
    assert "browser_fill_credential" in sections[1].text
    assert "notify" in sections[1].text


def test_prompt_version_hashes_rendered_sections_without_environment(tmp_path: Path) -> None:
    instance_path = _instance_with_prompt_files(tmp_path)
    instance = load_instance(instance_path)
    first = assemble_system_prompt(instance, (), date(2026, 8, 28))
    next_day = assemble_system_prompt(instance, (), date(2026, 8, 29))

    assert prompt_version(first) == "5caa826cc6df"
    assert prompt_version(next_day) == prompt_version(first)

    (instance_path / "SYSTEM.md").write_text("CHANGED BEHAVIOR", encoding="utf-8")
    changed = assemble_system_prompt(instance, (), date(2026, 8, 29))

    assert prompt_version(changed) != prompt_version(first)
