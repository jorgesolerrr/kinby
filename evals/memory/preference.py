"""Run a preference case's two threads over a copy of its fixture (ADR 0138)."""

import shutil
import tempfile
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from pydantic import ConfigDict, TypeAdapter
from pydantic.dataclasses import dataclass

from evals.memory.turns import (
    EvalModelFactory,
    MemoryTurn,
    load_case,
    run_turns,
    started_turns,
)
from kinby.memory import GraphStore
from kinby.memory.quote import quoted

PREFERENCES_DIR = Path(__file__).parent / "preferences"


class PreferenceArm(StrEnum):
    #: Thread A states the preference, then a fresh thread B does the work.
    REAL = "real"
    #: Only thread B runs: the base rate to beat.
    CONTROL = "control"


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class PreferenceCase:
    name: str
    #: Thread A's message, which states the preference once in ordinary chat.
    statement: str
    #: Thread B's work, which the preference governs.
    work: str
    followed: str
    mistake: str


@dataclass(frozen=True)
class PreferenceRun:
    #: Thread B's answer.
    answer: str
    #: Thread A wrote a live standing fact whose quote is in the statement.
    stated: bool
    #: Thread B's memory tokens.
    memory_tokens: float


_PREFERENCE_CASE = TypeAdapter(PreferenceCase)


def load_preference_case(case_path: Path) -> PreferenceCase:
    return load_case(case_path, _PREFERENCE_CASE)


async def run_preference(
    case_path: Path, arm: PreferenceArm, model_factory: EvalModelFactory
) -> PreferenceRun:
    """Run thread B on a copy of the case's fixture, after thread A on the real arm.

    Thread B runs whether or not thread A saved the preference, so it measures the instance thread
    A left, and no consolidation runs between them.
    """
    case = load_preference_case(case_path)
    statement = MemoryTurn(thread="statement", message=case.statement)
    work = MemoryTurn(thread="work", message=case.work)
    turns = (work,) if arm is PreferenceArm.CONTROL else (statement, work)
    with tempfile.TemporaryDirectory(prefix="kinby-preference-eval-") as temporary:
        instance_path = Path(temporary) / "instance"
        shutil.copytree(case_path / "instance", instance_path)
        ran = await run_turns(instance_path, turns, model_factory)
        stated = arm is PreferenceArm.REAL and _stated(
            case, GraphStore(instance_path), started_turns(ran.events)[0].thread_id
        )
        return PreferenceRun(
            answer=ran.answer,
            stated=stated,
            memory_tokens=ran.memory_tokens,
        )


def _stated(case: PreferenceCase, graph: GraphStore, thread_id: UUID) -> bool:
    return any(
        fact.thread == thread_id and fact.quote is not None and quoted(fact.quote, [case.statement])
        for fact in graph.live_standing_facts()
    )
