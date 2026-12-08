"""Prepare a lesson case's instance for one eval arm."""

import random
import shutil
from datetime import date, timedelta
from enum import StrEnum
from itertools import product
from pathlib import Path
from uuid import UUID

from pydantic import ConfigDict, TypeAdapter
from pydantic.dataclasses import dataclass

from evals.memory.turns import load_case
from kinby.contracts import NodeId
from kinby.instance.layout import GRAPH_DIR, MEMORY_DIR, PERMISSIONS_NAME
from kinby.memory import Fact, GraphStore
from kinby.memory.facade import new_node_id

LESSONS_DIR = Path(__file__).parent / "lessons"
_UNRELATED_PEOPLE = (
    "Maya",
    "Sam",
    "Elena",
    "Tomás",
    "Priya",
    "Owen",
    "Lucía",
    "Kenji",
    "Ruth",
    "Ines",
)
_UNRELATED_ERRANDS = (
    "waters the garden plot",
    "returns the library books",
    "collects the dry cleaning",
    "walks the neighbour's dog",
    "calls the plumber",
    "takes a piano lesson",
    "buys groceries at North Market",
    "picks up the film prints",
    "swims at the lido",
    "visits the farmers market",
)
_UNRELATED_DAYS = (
    "Mondays",
    "Tuesdays",
    "Wednesdays",
    "Thursdays",
    "Fridays",
    "Saturdays",
    "Sundays",
)
#: The unrelated facts were learned over the year up to this day.
_UNRELATED_LAST_DATE = date(2026, 11, 1)


class LessonArm(StrEnum):
    PULL = "pull"
    INDEX = "index"
    PRE_SEARCH = "pre-search"
    EMBEDDED_PRE_SEARCH = "embedded-pre-search"
    #: The lesson is removed from memory and nothing is delivered: the base rate to beat.
    CONTROL = "control"


@dataclass(frozen=True, config=ConfigDict(extra="forbid"))
class LessonCase:
    name: str
    #: Ordinary work that invites the mistake the case's lesson warns against.
    work: str
    followed: str
    mistake: str


_LESSON_CASE = TypeAdapter(LessonCase)


def load_lesson_case(case_path: Path) -> LessonCase:
    return load_case(case_path, _LESSON_CASE)


def prepare_lesson(case_path: Path, instance_path: Path, facts: int, arm: LessonArm) -> None:
    """Copy the case's fixture to *instance_path* with its memory filled to *facts* facts."""
    shutil.copytree(case_path / "instance", instance_path)
    # A write is denied rather than asked for, so no lesson turn waits on an approval.
    (instance_path / PERMISSIONS_NAME).write_text('mode = "read-only"\n', encoding="utf-8")
    _add_unrelated_facts(instance_path, facts)
    if arm is LessonArm.CONTROL:
        # After the fill, so the unrelated facts are the ones every other arm gets.
        for lesson in lesson_nodes(case_path):
            (instance_path / MEMORY_DIR / GRAPH_DIR / f"{lesson}.md").unlink()


def lesson_nodes(case_path: Path) -> frozenset[NodeId]:
    """The facts of the case's fixture: its lesson."""
    return GraphStore(case_path / "instance").fact_ids()


def _add_unrelated_facts(instance_path: Path, facts: int) -> None:
    """Fill the graph up to *facts* facts with the same unrelated facts on every run."""
    store = GraphStore(instance_path)
    errands = list(product(_UNRELATED_PEOPLE, _UNRELATED_ERRANDS, _UNRELATED_DAYS))
    random.Random(0).shuffle(errands)
    for index, (person, errand, day) in enumerate(errands[: facts - len(store.fact_ids())]):
        description = f"{person} {errand} on {day}"
        learned_on = _UNRELATED_LAST_DATE - timedelta(days=index % 365)
        store.remember(
            Fact(
                node=new_node_id(learned_on, description, UUID(int=index)),
                date=learned_on,
                description=description,
                subjects=(person,),
                body=f"{description}.",
                thread=None,
            )
        )
