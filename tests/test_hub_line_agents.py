"""A line's agent step runs on its engine on its workbench, and the hub reads each attempt's
transcript from there, through the hub contract."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue, SecretStr

from kinby.contracts import (
    FACTORY_GET,
    FACTORY_RUN_TRANSCRIPT,
    FACTORY_STEP_ADD,
    AgentStepRun,
    ClientStepRun,
    CodingClient,
    Engine,
    ErrorCode,
    ErrorEnvelope,
    FactoryGetCommand,
    FactoryResult,
    FactoryRunStatus,
    FactoryRunTranscript,
    FactoryRunTranscriptCommand,
    FactoryStepAddCommand,
    ReasoningEffort,
    RunFolder,
    StepEnding,
    StepResult,
)
from kinby.hub import Hub
from tests.test_factory_runs import settled
from tests.test_factory_waits import limited
from tests.test_hub import FakeControl, FakeRuntime, hub_at, hub_client
from tests.test_hub_factories import HOOKS, write_factory
from tests.test_hub_line_budgets import _updated
from tests.test_hub_line_runs import _handed_in, _line
from tests.test_hub_lines import _home
from tests.test_hub_notices import PUBLIC_URL
from tests.test_hub_workbenches import CEC_BACKEND

AGENTS = {
    "factory.yaml": """\
name: tickets
requires: { image: coder }
work_item: { issue: int }
steps:
  - id: implement
    kind: agent
    engine: claude
    prompt: prompts/implement.md
    model: claude-opus-5-5
    effort: high
    timeout: 90m
  - id: fix
    kind: agent
    engine: claude
    prompt: prompts/fix.md
    resume: implement
""",
    "prompts/implement.md": "Implement the issue.\n",
    "prompts/fix.md": "Fix what the review found.\n",
}


def _hub(tmp_path: Path, control: FakeControl, runtime: FakeRuntime, files=AGENTS) -> Hub:
    write_factory(tmp_path / "hub" / "factories" / "tickets", files)
    return hub_at(
        tmp_path / "hub",
        runtime=runtime,
        control=control,
        shipped_factories=tmp_path / "shipped",
        public_url=PUBLIC_URL,
    )


def test_an_agent_step_runs_its_engine_on_the_workbench_and_a_later_one_resumes_its_session(
    tmp_path,
):
    control = FakeControl()
    control.step_results = [StepResult(ending=StepEnding.CLEAN, session="claude-1")]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        [(_, implement), (_, fix)] = control.steps
        assert implement.step == ClientStepRun(
            client=CodingClient.CLAUDE,
            prompt="Implement the issue.\n",
            timeout_seconds=5400,
            model="claude-opus-5-5",
            effort=ReasoningEffort.HIGH,
        )
        assert implement.folder == RunFolder(branch=f"tickets/issue-12-{run.run_id.hex[:8]}")
        assert fix.step == ClientStepRun(
            client=CodingClient.CLAUDE,
            prompt="Fix what the review found.\n",
            resume="claude-1",
            timeout_seconds=3600,
        )
        assert [(attempt.step, attempt.session) for attempt in done.attempts] == [
            ("implement", "claude-1"),
            ("fix", None),
        ]

    asyncio.run(scenario())


def test_a_run_takes_each_added_step_and_records_only_the_values_of_an_existing_check(
    tmp_path,
):
    control = FakeControl()
    control.step_results = [
        StepResult(ending=StepEnding.CLEAN, session="claude-1", values={"branch": "agent/12"}),
        StepResult(ending=StepEnding.CLEAN),
        StepResult(ending=StepEnding.CLEAN, values={"branch": "agent/12-notes"}),
    ]
    runtime = FakeRuntime()
    checked = AGENTS["factory.yaml"].replace(
        "    timeout: 90m\n",
        "    timeout: 90m\n    check: record_branch\n    results: { branch: str }\n",
    )
    hub = _hub(
        tmp_path, control, runtime, AGENTS | {"factory.yaml": checked, "hooks/record.py": HOOKS}
    )
    client = hub_client(hub)

    async def added(after: str, step: dict[str, JsonValue], prompt: str) -> None:
        read = await client.call(FACTORY_GET, FactoryGetCommand(name="tickets"))
        assert isinstance(read, FactoryResult)
        command = FactoryStepAddCommand(
            name="tickets", after=after, step=step, prompt=prompt, hash=read.hash
        )
        assert isinstance(await client.call(FACTORY_STEP_ADD, command), FactoryResult)

    async def scenario() -> None:
        await _home(hub)
        await added(
            "implement",
            {"id": "docs", "kind": "agent", "engine": "claude", "prompt": "prompts/docs.md"},
            "Update the docs.\n",
        )
        await added(
            "docs",
            {
                "id": "notes",
                "kind": "agent",
                "engine": "claude",
                "prompt": "prompts/notes.md",
                "check": "record_branch",
                "results": {"branch": "str"},
            },
            "Write the release notes.\n",
        )
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        assert [
            (command.step.prompt, command.hook)
            for _, command in control.steps
            if isinstance(command.step, ClientStepRun)
        ] == [
            ("Implement the issue.\n", "record_branch"),
            ("Update the docs.\n", None),
            ("Write the release notes.\n", "record_branch"),
            ("Fix what the review found.\n", None),
        ]
        assert [(attempt.step, attempt.values) for attempt in done.attempts] == [
            ("implement", {"branch": "agent/12"}),
            ("docs", {}),
            ("notes", {"branch": "agent/12-notes"}),
            ("fix", {}),
        ]

    asyncio.run(scenario())


def test_a_limited_agent_step_parks_its_run_until_the_reset_and_spends_no_retry(tmp_path):
    control = FakeControl()
    refused = limited(timedelta(seconds=1))
    control.step_results = [
        refused,
        StepResult(ending=StepEnding.FAILED),
        StepResult(ending=StepEnding.CLEAN, session="claude-1"),
    ]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        async with asyncio.timeout(5):
            while (await settled(hub, run.run_id)).run.status is FactoryRunStatus.PARKED:
                await asyncio.sleep(0.01)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        assert [(a.step, a.attempt, a.ending) for a in done.attempts] == [
            ("implement", 1, StepEnding.LIMITED),
            ("implement", 2, StepEnding.FAILED),
            ("implement", 3, StepEnding.CLEAN),
            ("fix", 1, StepEnding.CLEAN),
        ]
        assert refused.resets_at is not None
        assert done.attempts[1].started_at >= refused.resets_at

    asyncio.run(scenario())


def _kinby(model: str) -> dict[str, str]:
    """The tickets factory with its first step on the kinby engine, naming *model*."""
    return AGENTS | {
        "factory.yaml": AGENTS["factory.yaml"]
        .replace("engine: claude", "engine: kinby", 1)
        .replace("    model: claude-opus-5-5\n", model, 1)
        .replace("    resume: implement\n", "")
    }


def test_an_agent_step_on_the_kinby_engine_asks_its_workbench_for_a_turn_with_its_model(
    tmp_path,
):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, _kinby("    model: anthropic:claude-opus-5-5\n"))
    client = hub_client(hub)
    keyed = CEC_BACKEND.model_copy(
        update={"secrets": CEC_BACKEND.secrets | {"ANTHROPIC_API_KEY": SecretStr("sk-ant")}}
    )

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime, keyed)

        run = await _handed_in(client, line, 12)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        [(_, implement), _] = control.steps
        assert implement.step == AgentStepRun(
            prompt="Implement the issue.\n", model="anthropic:claude-opus-5-5"
        )
        assert implement.folder == RunFolder(branch=f"tickets/issue-12-{run.run_id.hex[:8]}")

    asyncio.run(scenario())


def test_an_agent_step_on_the_kinby_engine_fails_when_it_and_its_line_name_no_model(tmp_path):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, _kinby(""))
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        stopped = await settled(hub, run.run_id)

        assert (stopped.run.status, stopped.run.step) == (FactoryRunStatus.NEEDS_HUMAN, "implement")
        assert stopped.attempts[-1].summary == (
            'Step "implement" runs on the kinby engine, and it and its line name no model.'
        )
        assert control.steps == []

    asyncio.run(scenario())


def test_the_hub_reads_an_attempts_transcript_from_the_runs_workbench(tmp_path):
    control = FakeControl()
    control.transcript = FactoryRunTranscript(events=[{"type": "result"}], cursor=None)
    control.step_results = [StepResult(ending=StepEnding.CLEAN, session="claude-1")]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)
        run = await _handed_in(client, line, 12)
        await settled(hub, run.run_id)
        asked = FactoryRunTranscriptCommand(run_id=run.run_id, step="fix", attempt=1)

        read = await client.call(FACTORY_RUN_TRANSCRIPT, asked)
        missing = await client.call(FACTORY_RUN_TRANSCRIPT, asked.model_copy(update={"attempt": 2}))

        assert read == control.transcript
        [(endpoint, command)] = control.transcripts_read
        assert endpoint.address == f"http://kinby-{line.workbench_id}:8787"
        assert command == asked
        assert isinstance(missing, ErrorEnvelope)
        assert missing.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def _falling_back(fallback: str) -> dict[str, str]:
    """The tickets factory with its implement step falling back to *fallback*."""
    return AGENTS | {
        "factory.yaml": AGENTS["factory.yaml"].replace(
            "    timeout: 90m\n", f"    timeout: 90m\n    fallback: {fallback}\n", 1
        )
    }


TO_CODEX = _falling_back("{ engine: codex, model: gpt-6.2-astra, effort: medium }")


def test_a_limited_step_runs_again_at_once_on_its_fallback_in_a_fresh_session(tmp_path):
    control = FakeControl()
    control.step_results = [
        limited(timedelta(hours=1)),
        StepResult(ending=StepEnding.CLEAN, session="codex-1"),
    ]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, TO_CODEX)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        [_, (_, fallback), (_, fix)] = control.steps
        assert fallback.step == ClientStepRun(
            client=CodingClient.CODEX,
            prompt="Implement the issue.\n",
            timeout_seconds=5400,
            model="gpt-6.2-astra",
            effort=ReasoningEffort.MEDIUM,
        )
        assert isinstance(fix.step, ClientStepRun)
        assert (fix.step.client, fix.step.resume) == (CodingClient.CLAUDE, None)
        assert [(a.step, a.engine, a.model, a.ending) for a in done.attempts] == [
            ("implement", Engine.CLAUDE, "claude-opus-5-5", StepEnding.LIMITED),
            ("implement", Engine.CODEX, "gpt-6.2-astra", StepEnding.CLEAN),
            ("fix", Engine.CLAUDE, None, StepEnding.CLEAN),
        ]

    asyncio.run(scenario())


def test_a_later_step_continues_a_fallbacks_session_on_the_same_engine(tmp_path):
    control = FakeControl()
    control.step_results = [
        limited(timedelta(hours=1)),
        StepResult(ending=StepEnding.CLEAN, session="claude-2"),
    ]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, _falling_back("{ engine: claude, model: sonnet }"))
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        await settled(hub, run.run_id)

        [_, (_, fallback), (_, fix)] = control.steps
        assert isinstance(fallback.step, ClientStepRun)
        assert (fallback.step.model, fallback.step.resume) == ("sonnet", None)
        assert isinstance(fix.step, ClientStepRun)
        assert fix.step.resume == "claude-2"

    asyncio.run(scenario())


#: The tickets factory on agy, its implement step falling back to Claude Code.
ON_AGY = AGENTS | {
    "factory.yaml": AGENTS["factory.yaml"]
    .replace("engine: claude", "engine: agy")
    .replace("model: claude-opus-5-5", "model: gemini-4-neon-high")
    .replace("    timeout: 90m\n", "    timeout: 90m\n    fallback: { engine: claude }\n", 1)
}


def test_an_agy_step_resumes_the_session_of_an_earlier_agy_step(tmp_path):
    control = FakeControl()
    control.step_results = [StepResult(ending=StepEnding.CLEAN, session="agy-1")]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, ON_AGY)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        await settled(hub, run.run_id)

        [(_, implement), (_, fix)] = control.steps
        assert implement.step == ClientStepRun(
            client=CodingClient.AGY,
            prompt="Implement the issue.\n",
            timeout_seconds=5400,
            model="gemini-4-neon-high",
            effort=ReasoningEffort.HIGH,
        )
        assert isinstance(fix.step, ClientStepRun)
        assert (fix.step.client, fix.step.resume) == (CodingClient.AGY, "agy-1")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("files", "fallback", "fix"),
    [
        (
            _falling_back("{ engine: agy, model: gemini-4-neon-xhigh }"),
            (CodingClient.AGY, "gemini-4-neon-xhigh"),
            CodingClient.CLAUDE,
        ),
        (ON_AGY, (CodingClient.CLAUDE, None), CodingClient.AGY),
    ],
    ids=["claude-to-agy", "agy-to-claude"],
)
def test_a_limited_step_switches_between_agy_and_another_engine_and_the_next_starts_afresh(
    tmp_path, files, fallback, fix
):
    control = FakeControl()
    control.step_results = [
        limited(timedelta(hours=1)),
        StepResult(ending=StepEnding.CLEAN, session="fallback-1"),
    ]
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, files)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)

        run = await _handed_in(client, line, 12)
        done = await settled(hub, run.run_id)

        assert done.run.status is FactoryRunStatus.DONE
        [_, (_, fell_back), (_, fixed)] = control.steps
        assert isinstance(fell_back.step, ClientStepRun)
        assert (fell_back.step.client, fell_back.step.model) == fallback
        assert isinstance(fixed.step, ClientStepRun)
        assert (fixed.step.client, fixed.step.resume) == (fix, None)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("line_model", "model"),
    [("google:gemini-4-neon-high", "gemini-4-neon-high"), ("anthropic:claude-sonnet-5", None)],
    ids=["google", "anthropic"],
)
def test_an_agy_step_naming_no_model_takes_the_lines_only_when_it_is_googles(
    tmp_path, line_model, model
):
    files = ON_AGY | {
        "factory.yaml": ON_AGY["factory.yaml"].replace("    model: gemini-4-neon-high\n", "")
    }
    control = FakeControl()
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, files)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _updated(client, await _line(client, runtime), model=line_model)

        await settled(hub, (await _handed_in(client, line, 12)).run_id)

        steps = [command.step for _, command in control.steps]
        assert [step.model for step in steps if isinstance(step, ClientStepRun)] == [model, model]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("own_resets", "fallback_resets"),
    [(timedelta(seconds=1), timedelta(hours=1)), (timedelta(hours=1), timedelta(seconds=1))],
    ids=["own-first", "fallback-first"],
)
def test_a_limited_fallback_parks_the_run_until_the_earlier_reset_then_tries_its_own_engine(
    tmp_path, own_resets, fallback_resets
):
    control = FakeControl()
    runtime = FakeRuntime()
    hub = _hub(tmp_path, control, runtime, TO_CODEX)
    client = hub_client(hub)

    async def scenario() -> None:
        await _home(hub)
        line = await _line(client, runtime)
        own, fallback = limited(own_resets), limited(fallback_resets)
        control.step_results = [
            own,
            fallback,
            StepResult(ending=StepEnding.CLEAN, session="claude-1"),
        ]

        run = await _handed_in(client, line, 12)
        async with asyncio.timeout(5):
            while (done := await settled(hub, run.run_id)).run.status is FactoryRunStatus.PARKED:
                await asyncio.sleep(0.01)

        assert done.run.status is FactoryRunStatus.DONE
        earlier = min(reset for reset in (own.resets_at, fallback.resets_at) if reset is not None)
        assert done.attempts[2].started_at >= earlier
        assert [(a.step, a.engine, a.ending) for a in done.attempts] == [
            ("implement", Engine.CLAUDE, StepEnding.LIMITED),
            ("implement", Engine.CODEX, StepEnding.LIMITED),
            ("implement", Engine.CLAUDE, StepEnding.CLEAN),
            ("fix", Engine.CLAUDE, StepEnding.CLEAN),
        ]

    asyncio.run(scenario())
