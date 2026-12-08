import asyncio
from pathlib import Path

import pytest
from langchain_core.messages import AIMessageChunk

from evals.memory.lesson import LESSONS_DIR, LessonArm, prepare_lesson
from evals.memory.preference import (
    PREFERENCES_DIR,
    PreferenceArm,
    PreferenceRun,
    load_preference_case,
    run_preference,
)
from kinby.core.prompt import MEMORY_GUIDANCE
from kinby.core.turn_runner import LangGraphRunner
from kinby.instance import load_instance
from kinby.instance.layout import SYSTEM_NAME
from kinby.memory.recap import StructuredRecap
from tests.test_memory_tools import ScriptedModel
from tests.test_reminder_tools import done, using

_PREFERENCES = sorted(path for path in PREFERENCES_DIR.iterdir() if path.is_dir())
_WORK = AIMessageChunk(content="The work.")
_SAVED = "The user's preference, saved from thread A."


class PreferenceModel(ScriptedModel):
    """Scripts the turns. Every preference fixture recaps without a model."""

    def with_structured_output(self, schema, *, method, include_raw) -> StructuredRecap:
        raise AssertionError("A preference fixture's recap asked the model.")


def saving(**arguments: object) -> AIMessageChunk:
    return using(
        "remember", description="The preference", subjects=["preference"], body=_SAVED, **arguments
    )


def preference_run(
    case_path: Path, arm: PreferenceArm, responses: list[AIMessageChunk]
) -> tuple[PreferenceRun, PreferenceModel]:
    model = PreferenceModel(responses)
    ran = asyncio.run(asyncio.wait_for(run_preference(case_path, arm, lambda _: model), 10))
    return ran, model


@pytest.mark.parametrize("case_path", _PREFERENCES, ids=[path.name for path in _PREFERENCES])
def test_a_standing_remember_quoting_thread_a_states_the_preference_and_reaches_thread_b(
    case_path: Path,
) -> None:
    case = load_preference_case(case_path)

    ran, model = preference_run(
        case_path,
        PreferenceArm.REAL,
        [saving(standing=True, quote=case.statement), done(), _WORK],
    )

    assert ran.stated
    assert ran.answer == "The work."
    [system, *_, work] = model.messages[-1]
    assert _SAVED in system.text
    assert case.work in work.text


@pytest.mark.parametrize("case_path", _PREFERENCES, ids=[path.name for path in _PREFERENCES])
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"standing": True, "quote": "Something the user never wrote."}, id="bad"),
        pytest.param({"standing": True}, id="missing"),
        pytest.param({}, id="not standing"),
    ],
)
def test_a_remember_short_of_a_quoted_standing_fact_fails_stated_and_thread_b_still_runs(
    case_path: Path, arguments: dict[str, object]
) -> None:
    case = load_preference_case(case_path)

    ran, model = preference_run(case_path, PreferenceArm.REAL, [saving(**arguments), done(), _WORK])

    assert not ran.stated
    assert ran.answer == "The work."
    [system, *_, work] = model.messages[-1]
    assert _SAVED not in system.text
    assert case.work in work.text


@pytest.mark.parametrize("case_path", _PREFERENCES, ids=[path.name for path in _PREFERENCES])
def test_the_control_arm_skips_thread_a_and_runs_only_the_work(case_path: Path) -> None:
    case = load_preference_case(case_path)

    ran, model = preference_run(case_path, PreferenceArm.CONTROL, [_WORK])

    assert not ran.stated
    assert ran.answer == "The work."
    [messages] = model.messages
    assert case.work in messages[-1].text
    assert not any(case.statement in message.text for message in messages)


def test_thread_bs_memory_tokens_count_the_standing_fact_thread_a_saved() -> None:
    [case_path, *_] = _PREFERENCES
    case = load_preference_case(case_path)

    saved, _ = preference_run(
        case_path, PreferenceArm.REAL, [saving(standing=True, quote=case.statement), done(), _WORK]
    )
    control, _ = preference_run(case_path, PreferenceArm.CONTROL, [_WORK])

    assert saved.memory_tokens > control.memory_tokens


def test_thread_bs_memory_tokens_ignore_standing_facts_written_during_thread_b() -> None:
    [case_path, *_] = _PREFERENCES
    case = load_preference_case(case_path)

    plain, _ = preference_run(case_path, PreferenceArm.CONTROL, [_WORK])
    writing, model = preference_run(
        case_path, PreferenceArm.CONTROL, [saving(standing=True, quote=case.work), _WORK]
    )

    assert "the-preference" in model.messages[-1][-1].text
    assert writing.memory_tokens == plain.memory_tokens


def test_the_lessons_pull_arm_leaves_the_instance_prompt_to_the_shipped_preamble(
    tmp_path: Path,
) -> None:
    case_path = LESSONS_DIR / "release-branch-from-main"
    instance_path = tmp_path / "instance"

    prepare_lesson(case_path, instance_path, 10, LessonArm.PULL)

    fixture = (case_path / "instance" / SYSTEM_NAME).read_text(encoding="utf-8")
    assert (instance_path / SYSTEM_NAME).read_text(encoding="utf-8") == fixture
    runner = LangGraphRunner(load_instance(instance_path))
    assert MEMORY_GUIDANCE in runner.prepare_for_turn().system_prompt
