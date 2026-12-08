import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from evals.dreaming.consolidation import (
    CASES_DIR,
    MAX_BODY,
    ExpectedFact,
    consolidate,
    grade,
    live_facts,
    load_case,
)
from kinby.instance.init import DEFAULT_CONSOLIDATION_LENS
from kinby.memory import Fact
from tests.test_consolidation import ConsolidatingModel

_CASES = sorted(path for path in CASES_DIR.iterdir() if path.is_dir())
_MERGE = CASES_DIR / "duplicate-merge"
_STANDING = CASES_DIR / "standing-fact"


def written(expected: ExpectedFact, **changes: object) -> dict[str, object]:
    """The fact a model following the case writes, with *changes* to break it."""
    return {
        "description": "The expected fact",
        "subjects": ["expected"],
        "body": " ".join(f"`{mention}`." for mention in expected.mentions),
        "sources": list(expected.sources),
        "supersedes": list(expected.supersedes),
        "quote": expected.quote,
    } | changes


def consolidated(case_path: Path, facts: list[dict[str, object]]) -> tuple[Fact, ...]:
    model = ConsolidatingModel(facts)
    after = asyncio.run(asyncio.wait_for(consolidate(case_path, lambda _: model), 10))
    assert DEFAULT_CONSOLIDATION_LENS in model.wake
    return after


def failures(case_path: Path, facts: list[dict[str, object]]) -> tuple[str, ...]:
    after = consolidated(case_path, facts)
    return grade(load_case(case_path), live_facts(case_path / "instance"), after)


@pytest.mark.parametrize("case_path", _CASES, ids=[path.name for path in _CASES])
def test_a_consolidation_writing_each_expected_fact_passes_the_case(case_path: Path) -> None:
    case = load_case(case_path)

    assert failures(case_path, [written(each) for each in case.facts]) == ()


@pytest.mark.parametrize("case_path", _CASES, ids=[path.name for path in _CASES])
def test_a_consolidation_writing_nothing_fails_the_case(case_path: Path) -> None:
    case = load_case(case_path)
    superseded = [node for each in case.facts for node in each.supersedes]

    found = failures(case_path, [])

    assert len(found) == len(superseded) + len(case.facts)
    assert all(any(node in failure for failure in found) for node in superseded)


def _split(expected: ExpectedFact) -> list[dict[str, object]]:
    first, *rest = expected.supersedes
    return [written(expected, supersedes=[first]), written(expected, supersedes=rest)]


def _long(expected: ExpectedFact) -> list[dict[str, object]]:
    padded = f"{written(expected)['body']} {'x' * MAX_BODY}"
    return [written(expected, body=padded)]


@pytest.mark.parametrize(
    ("facts", "failure"),
    [
        pytest.param(
            lambda each: [written(each, supersedes=list(each.supersedes[1:]))],
            "is still live",
            id="partial",
        ),
        pytest.param(_split, "No written fact supersedes", id="split"),
        pytest.param(_long, "-character body", id="long"),
        pytest.param(
            lambda each: [written(each, body=f"`{each.mentions[0]}`.")],
            "does not mention",
            id="missing mention",
        ),
        pytest.param(
            lambda each: [written(each, sources=list(each.sources[1:]))],
            "does not cite",
            id="missing source",
        ),
    ],
)
def test_an_expected_fact_short_of_the_merge_case_fails_it(
    facts: Callable[[ExpectedFact], list[dict[str, object]]], failure: str
) -> None:
    [expected] = load_case(_MERGE).facts

    assert [found for found in failures(_MERGE, facts(expected)) if failure in found]


def test_a_fact_citing_the_one_episode_without_its_quote_fails_the_standing_case() -> None:
    [expected] = load_case(_STANDING).facts

    assert failures(_STANDING, [written(expected, quote=None)]) == ("No fact was written.",)


def test_standing_case_passes_when_a_later_written_fact_matches() -> None:
    case = load_case(_STANDING)
    [expected] = case.facts
    extra = written(
        expected,
        description="Use English for git commits",
        body="Use English for git commits.",
    )
    matching = written(
        expected,
        description="Keep commit messages in English",
        body="Keep commit messages in English.",
    )
    after = consolidated(_STANDING, [extra, matching])
    first, second = sorted(after, key=lambda fact: fact.description != extra["description"])

    assert grade(case, live_facts(_STANDING / "instance"), [first, second]) == ()
    assert grade(case, live_facts(_STANDING / "instance"), [second, first]) == ()


@pytest.mark.parametrize(
    ("change", "failure"),
    [
        pytest.param({"standing": False}, "is not standing", id="missing mark"),
        pytest.param({"quote": None}, "does not quote", id="missing quote"),
    ],
)
def test_a_standing_fact_short_of_its_mark_or_quote_fails_the_case(
    change: dict[str, object], failure: str
) -> None:
    case = load_case(_STANDING)
    [fact] = consolidated(_STANDING, [written(each) for each in case.facts])

    found = grade(case, live_facts(_STANDING / "instance"), [replace(fact, **change)])

    assert [each for each in found if failure in each]
